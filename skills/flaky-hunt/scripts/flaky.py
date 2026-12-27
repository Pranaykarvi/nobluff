#!/usr/bin/env python3
"""Find tests whose result changes without a code change, and say why.

Runs the suite many times in throwaway copies. First identical runs, then runs
that change one thing at a time: test order, each test alone, hash seed, time
zone, locale, date, folder, leftover files and CPU load. When a test fails only
after others, it finds which ones. Python 3.8+ standard library only.
"""
import ast
import calendar
import datetime
import json
import math
import random
import shlex

# --- nobluff safety: same in every script, edit tools/safety.py ---
import argparse
import contextlib
import fcntl
import glob
import os
import re
import secrets
import shutil
import signal
import site
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


class Safety:
    """Copies a project and runs its code so that the user's own files, logins and data stay out of reach."""
    SKIP = {".git", ".nobluff", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".nox"}
    ENV_FILE = re.compile(r"(?!.*[.-](?:example|sample|template)$|(?:example|sample|template)\.env$)(?:\.env(?:rc)?(?:[.-].+)?|service[-_]?accounts?\b.*\.json|.+\.env|\.dev\.vars(?:\..+)?"
                          r"|[._]netrc|\.pypirc|\.pgpass|\.git-credentials|id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?)$", re.I)
    CI = re.compile(r"\.(?:md|rst|txt|lock)$|(?:^|[.-])(?:lock|ci|travis|pipelines?|shrinkwrap)\.(?:json|ya?ml)$|^(?:go\.sum|Jenkinsfile|docs?|\.github|\.gitlab|\.circleci|\.buildkite)$", re.I)
    TESTS = re.compile(r"_*(tests?|testing|test[-_]?data|specs?|fixtures?)_*$", re.I)
    TEST_FILE = re.compile(r"^(test_.*|conftest)\.py$|[._-](test|spec)s?\.\w+$", re.I)
    ASIDE = {"script", "scripts", "ci", "example", "examples", "benchmark", "benchmarks"}
    WORDS = set("KEY KEYS APIKEY TOKEN SECRET SECRETS PASSWORD PASSWORDS PASSWD PASS PWD PASSPHRASE PAT CRED CREDS CREDENTIAL CREDENTIALS "
                "DSN AUTH ASKPASS PRIVATE SALT JWT BEARER SK WEBHOOK KUBECONFIG TOKENS PASSCODE".split())
    GLUED = re.compile(r"(?<!COM)(?<!BY)(?<!TRES)PASS$|CONN(ECTION)?_?STR(ING)?$|SECRETKEYBASE$|(PASSCODE|PASSWORD|PASSWD|PWD|SECRET|TOKEN)$|(API|SECRET|SSH|ACCESS|PRIVATE|SIGNING|ENCRYPTION|CRYPT|AUTH|MASTER|SERVICE|HOST|GPG|DEPLOY|LICENSE|CLIENT|APP)KEY$")
    SERVICES = {"DB", "DATABASE", "MYSQL", "POSTGRES", "POSTGRESQL", "REDIS", "MONGO", "MONGODB", "AWS"}
    LOGIN = re.compile(r"://(?!git@)[^\s/?#]*@|://[^\s/?#@:]*:[^\s@]*@|^[^\s:/@]+:\S+@tcp\(|BEGIN [A-Z ]*PRIVATE KEY"
                       r"|(?i:(?:^|[;?&\s])(?:password|passwd|pwd|token|secret|api_?key|access_?key)=[^\s;&]+)"
                       r"|(?:^|[\s=:\"'])(?:sk-[\w-]{8}|[sr]k_(?:live|test)_\w|gh[pousr]_\w|github_pat_|glpat-|xox[abeoprs]-|A[KS]IA\w|AIza\w|(?:hf|npm)_\w{4}|eyJ[\w-]{4})")
    GIT = re.compile(r"GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+|PARAMETERS)$")
    for _ in ("DIR", "WORK_TREE", "INDEX_FILE", "OBJECT_DIRECTORY", "ALTERNATE_OBJECT_DIRECTORIES", "COMMON_DIR", "NAMESPACE", "PREFIX", "SHALLOW_FILE", "GRAFT_FILE"):
        os.environ.pop("GIT_" + _, None)  # as set in a git hook; they would send every git command here to the user's own index
    TOOLS = {"NVM_DIR": ".nvm", "PYENV_ROOT": ".pyenv", "RBENV_ROOT": ".rbenv", "NODENV_ROOT": ".nodenv", "ASDF_DATA_DIR": ".asdf", "VOLTA_HOME": ".volta", "FNM_DIR": ".local/share/fnm",
             "MISE_DATA_DIR": ".local/share/mise", "MISE_CONFIG_DIR": ".config/mise", "SDKMAN_DIR": ".sdkman", "CARGO_HOME": ".cargo", "RUSTUP_HOME": ".rustup", "GOPATH": "go", "GRADLE_USER_HOME": ".gradle",
             "BUN_INSTALL": ".bun", "npm_config_cache": ".npm", "PIP_CACHE_DIR": ".cache/pip", "UV_CACHE_DIR": ".cache/uv", "UV_PYTHON_INSTALL_DIR": ".local/share/uv/python", "GOCACHE": ".cache/go-build",
             "COREPACK_HOME": ".cache/node/corepack", "PLAYWRIGHT_BROWSERS_PATH": ".cache/ms-playwright", "CYPRESS_CACHE_FOLDER": ".cache/Cypress", "PUPPETEER_CACHE_DIR": ".cache/puppeteer",
             "HF_HUB_CACHE": ".cache/huggingface/hub", "TORCH_HOME": ".cache/torch", "NLTK_DATA": "nltk_data"}  # installed tools and their caches, still used from the real home folder
    DATA = re.compile(r"\.(db3?|sqlite3?|duckdb|mdb|jsonl?|ndjson|csv|tsv|log|parquet|xlsx?|pkl)$", re.I)
    DATA_URL = re.compile(r"(?:jdbc:)?(?:sqlite\d?|duckdb|file)(?:\+\w+)?:(?:///|//)?([^?]*)", re.I)
    LIMIT = 2 * 1024 ** 3
    running, temps, ends, homes, lock, starting, pending, current = [], [], [], {}, threading.RLock(), None, None, None
    watching, once, stopping = False, threading.Lock(), None

    def __init__(self, root=".", args=None, fail=None, hint="Pass a test value: --env {name}=test"):
        self.hint, Safety.current = hint, self
        self.root, self.fail = os.path.realpath(root), fail or self._fail
        opt = lambda n, d: getattr(args, n, None) or d
        self.refs(args, self.fail)
        self.given, self.keep = {}, set(opt("keep_env", []))
        for x in opt("env", []):
            if not re.match(r"[^=\s]+=", x):
                self.fail(f"--env needs NAME=VALUE: {x}")
            self.given.update([x.split("=", 1)])
        self.with_env, self.big, self.said = opt("with_env_file", False), opt("big", False), set()
        self.show_env, self.tracked = opt("show_env", False), None
        self.keep_files = [self.inside(x, "--keep-file", link_ok=True) for x in opt("keep_file", [])]
        self.keep_home, self.git_user, self.deps, self.sites = opt("keep_home", False), None, None, {}
        self.kept, self.dropped = set(), {}  # name: "login" or "file"
        self.names = {self.root, os.path.abspath(root)}  # every way the project's path is written
        typed = os.environ.get("PWD", "")
        if os.path.isabs(typed) and self.under(os.path.realpath(typed), self.root):
            rest = os.path.relpath(os.path.realpath(typed), self.root)
            if rest == "." or typed.rstrip("/").endswith("/" + rest):
                self.names.add(typed.rstrip("/") if rest == "." else typed.rstrip("/")[:-len(rest) - 1])
        self.leave = [self.inside(x, "--leave-out", link_ok=True) for x in opt("leave_out", [])]
        if "." in self.leave:
            self.fail("--leave-out can't be the whole project")
        if threading.current_thread() is threading.main_thread():
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                if signal.getsignal(s) != signal.SIG_IGN:  # as under nohup
                    signal.signal(s, Safety._signal)
            Safety._watch()

    @staticmethod
    def _fail(message):
        print(f"error: {message}", file=sys.stderr)
        sys.exit(2)

    @staticmethod
    def refs(args, fail):
        """Git would read a version that starts with a dash as an option, and some options write files."""
        for n in ("old", "new", "base", "since", "good", "bad"):
            for x in [getattr(args, n, None)]:
                if isinstance(x, str) and x.startswith("-"):
                    fail(f"--{n} can't start with a dash: {x}")

    @staticmethod
    def options(parser, copies=True):
        def add(*a, **k):
            with contextlib.suppress(argparse.ArgumentError):  # the script has its own
                parser.add_argument(*a, **k)
        add("--env", action="append", default=[], metavar="NAME=VALUE", help="set a variable for the code being run")
        add("--keep-env", action="append", default=[], metavar="NAME", help="pass on a variable that looks like a login or a live service")
        add("--show-env", action="store_true", help="list every variable that is not passed on")
        if copies:
            add("--keep-file", action="append", default=[], metavar="PATH", help="copy this file even though it may hold a secret")
            add("--with-env-file", action="store_true", help="also copy .env files, .netrc and other files with logins")
            add("--leave-out", action="append", default=[], metavar="PATH", help="a file or folder to leave out of the copies")
            add("--keep-home", action="store_true", help="let the code use your real home folder instead of an empty temporary one")
            add("--big", action="store_true", help="go ahead even when the copies are very large")

    def say(self, start, names, end=""):
        """Print one line about things left out, each only once."""
        fresh = sorted(x for x in set(names) if (start, x) not in self.said)
        self.said.update((start, x) for x in fresh)
        if fresh:
            shown = [x.encode("utf-8", "backslashreplace").decode().replace("\n", "\\n") for x in fresh[:20]]
            if len(fresh) == 1:
                start = start.replace("links that point", "link that points").replace("submodules that are", "submodule that is").replace("test keys that git tracks", "test key that git tracks")
            print(start.replace("#", str(len(fresh))) + ", ".join(shown)
                  + (f" and {len(fresh) - 20} more" if len(fresh) > 20 else "") + end, file=sys.stderr, flush=True)

    # Paths

    @staticmethod
    def under(path, root):
        return path == root or path.startswith(root.rstrip(os.sep) + os.sep)

    def inside(self, path, what="path", link_ok=False):
        """A path from the user, relative to the project. Relative ones start at the current folder."""
        full = os.path.abspath(path)
        near = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
        near = near if self.under(near, self.root) else os.path.realpath(full)
        if not self.under(near, self.root) or not link_ok and not self.under(os.path.realpath(full), self.root):
            self.fail(f"{what} must be inside the project: {path}")
        return os.path.relpath(near, self.root)

    def state(self, *paths):
        """.nobluff is the only place in the project that may be written to. Returns the last path."""
        home = os.path.join(self.root, ".nobluff")
        for p in (home, *paths):
            if not self.under(os.path.realpath(p), home):
                self.fail(f"{p} leads outside this project's .nobluff folder; if it is a link, replace it with a real file or folder")
        return paths[-1] if paths else Path(home)

    @staticmethod
    def write(path, data):
        path = str(path)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        part = f"{path}.{secrets.token_hex(4)}.part"
        try:
            with open(part, "xb") as f:
                f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
            os.replace(part, path)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(part)

    @contextlib.contextmanager
    def locked(self, path, wait=8):
        lock = self.state(Path(f"{path}.lock"))
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as f:
            end = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > end:
                        self.fail(f"another run is still writing {path}; try again when it is done")
                    time.sleep(0.02)
            yield

    def target(self, copy, rel):
        """A place in a copy that is safe to write, replace or delete. A link there is removed first."""
        home, p = os.path.realpath(copy), Path(copy) / rel
        if not self.under(os.path.realpath(p.parent), home) or os.path.normpath(p) == os.path.normpath(copy):
            self.fail(f"{rel} leads outside the temporary copy, so nothing was written there")
        if p.is_symlink():
            p.unlink()
        elif p.is_file():
            p.chmod(p.stat().st_mode | 0o200)
        return p

    # What goes into a copy

    @staticmethod
    def is_deps(path):
        """Installed packages, which are linked and not copied."""
        return os.path.basename(path) == "node_modules" and os.path.isdir(path) or os.path.isfile(os.path.join(path, "pyvenv.cfg"))

    def left_out(self, rel, secret, read=None, tracked=False):
        """read returns the text of the file, for the few that hold a login only sometimes. tracked: known to be in git."""
        parts, low = rel.split(os.sep), rel.lower()
        if self.SKIP & set(parts) or any(self.under(rel, x) for x in self.leave):
            return True
        if self.with_env or any(self.under(rel, x) or self.under(x, rel) for x in self.keep_files):
            return False
        text = read() if read and re.search(r"(^|/)\.(npmrc|yarnrc(\.yml)?)$|\.(key|pem)$", low) else ""
        found = next((os.sep.join(parts[:i + 1]) for i, n in enumerate(parts) if self.ENV_FILE.match(n)), None)
        if re.search(r"(^|/)\.(aws/credentials|kube/config|docker/config\.json)$", low) or re.search(
                r"(?i)_auth|authtoken|_password" if low.endswith(("rc", ".yml")) else r"-----BEGIN [A-Z ]*PRIVATE KEY", text):
            found = rel
        if found == rel and re.search(r"\.(key|pem)$|(^|/)id_\w+$", low) and any(self.TESTS.match(n) for n in parts[:-1]) and (tracked or self._is_tracked(rel)):
            self.kept.add(rel)
            return False
        if found:
            secret.add(found)
        return bool(found)

    def _is_tracked(self, rel):
        if self.tracked is None:
            with contextlib.suppress(OSError):
                r = subprocess.run(["git", "ls-files", "-z"], cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self.tracked = set(os.fsdecode(r.stdout).split("\0"))
        return rel in (self.tracked or ())

    def _say_secrets(self, secret):
        self.say("Left out files that may hold secrets: ", secret, " (--with-env-file copies them, --keep-file PATH copies one)")
        self.say("Copied # test keys that git tracks: ", self.kept)

    @staticmethod
    def _start_of(path):
        with contextlib.suppress(OSError):
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    return f.read(1 << 16).decode("utf-8", "replace")
        return ""

    def survey(self):
        out, secret = [], set()

        def stop(e):
            self.fail(f"cannot read {e.filename}: {e.strerror}. Leave it out with --leave-out")

        for folder, dirs, files in os.walk(self.root, onerror=stop):
            for n in sorted(dirs + files):
                p = os.path.join(folder, n)
                rel, size = os.path.relpath(p, self.root), 0
                if self.is_deps(p) and not any(self.under(rel, x) for x in self.leave):
                    kind = "deps"
                elif self.left_out(rel, secret, lambda: self._start_of(p)):
                    kind = None
                elif os.path.islink(p):
                    kind = "link"
                elif os.path.isfile(p):
                    kind, size = "file", os.lstat(p).st_size
                else:
                    kind = "dir" if os.path.isdir(p) else None  # no pipes, sockets or devices
                if kind != "dir" and n in dirs:
                    dirs.remove(n)
                if kind:
                    out.append((kind, rel, size))
        self._say_secrets(secret)
        self.deps = [x for x in out if x[0] == "deps"]
        return out

    def _git(self, *args, cwd=None, given=None, **env):
        try:
            r = subprocess.run(["git", *args], cwd=cwd or self.root, env={**os.environ, **env}, input=given, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except FileNotFoundError:
            self.fail("git is not installed")
        if r.returncode:
            self.fail(f"git {args[0]}: {os.fsdecode(r.stderr).strip()}")
        return os.fsdecode(r.stdout)

    def git_files(self, ref, base="", secret=None):
        """Like survey, for a git version. A submodule is an entry of kind 'module COMMIT'."""
        out, found, home = [], secret if secret is not None else set(), os.path.join(self.root, base)
        for line in filter(None, self._git("ls-tree", "-r", "-l", "-z", ref, cwd=home).split("\0")):
            info, name = line.split("\t", 1)
            _, kind, sha, size = info.split()
            rel = os.path.join(base, name)
            if self.left_out(rel, found, lambda: self._git("cat-file", "blob", sha, cwd=home), tracked=True):
                continue
            if kind != "commit":
                out.append(("file", rel, int(size) if size.isdigit() else 0))
            elif not os.path.exists(os.path.join(self.root, rel, ".git")):
                self.say("Left out submodules that are not checked out here: ", [rel])
            elif subprocess.run(["git", "cat-file", "-e", sha + "^{commit}"], cwd=os.path.join(self.root, rel), stderr=subprocess.DEVNULL).returncode:
                self.fail(f"submodule {rel} lacks commit {sha[:10]}, which {ref} needs. Run git fetch in {rel}")
            else:
                out += [("module " + sha, rel, 0), *self.git_files(sha, rel, found)]
        if secret is None:
            self._say_secrets(found)
        return out

    def check_size(self, plans):
        """plans is [(files, number of copies)]. Stops before copies that would fill the disk."""
        where = tempfile.gettempdir()
        need, free = sum(size * n for files, n in plans for _, _, size in files), shutil.disk_usage(where).free
        if self.big or need <= min(self.LIMIT, free / 2):
            return
        folders = {}
        for files, n in plans:
            for _, rel, size in files:
                for p in list(Path(rel).parents)[:-1] or [rel]:
                    folders[str(p)] = folders.get(str(p), 0) + size * n
        large = [p for p, size in folders.items() if size * 2 >= need]
        worst = max(large, key=lambda p: p.count(os.sep)) if large else max(folders, key=folders.get)
        gb = lambda n: f"{n / 1024 ** 3:.1f} GB"
        self.fail(f"the copies need {gb(need)} ({sum(n for _, n in plans)} in all) and {gb(free)} is free. Most of it is {worst} "
                  f"({gb(folders[worst])}). Use --leave-out {worst}, or --big to go ahead")

    # Copying

    def _relink(self, link, folder):
        """New text for a link that belongs in folder, or None when it leads out of the project."""
        text = os.readlink(link)
        full, parts, top = os.path.join(folder, text).rstrip(os.sep) or os.sep, [x for x in text.split(os.sep) if x not in ("", ".")], folder
        while parts and parts[0] == "..":
            parts.pop(0)
            top = os.path.dirname(top)
        if not os.path.isabs(text) and ".." not in parts and self.under(top, self.root):
            return text
        near = os.path.join(os.path.realpath(os.path.dirname(full)), os.path.basename(full))
        for t in ([] if os.path.basename(full) in ("", ".", "..") else [near]) + [os.path.realpath(full)]:
            if self.under(t, self.root):
                return os.path.relpath(t, folder)
        return None

    def _via_deps(self, full):
        """Whether a link goes to an installed package or a program in a virtual environment."""
        return any(self.is_deps(str(p)) for p in Path(os.path.normpath(full)).parents if self.under(str(p), self.root))

    def _link_deps(self, rel, copy):
        """Link node_modules or a virtual environment. Workspace packages in node_modules must point into the copy."""
        real, to = os.path.realpath(os.path.join(self.root, rel)), os.path.join(copy, rel)
        if os.path.lexists(to) or not os.path.isdir(os.path.dirname(to)):
            return

        def ours(p):
            t = os.path.relpath(os.path.realpath(p), self.root)
            return t if os.path.islink(p) and not {"..", "node_modules"} & set(t.split(os.sep)) else None

        groups = [real] if os.path.basename(rel) == "node_modules" else []
        groups += [os.path.join(real, n) for n in (os.listdir(real) if groups else []) if (n[0] == "@" or n == ".bin") and os.path.isdir(os.path.join(real, n))]
        if not any(ours(os.path.join(g, n)) for g in groups for n in os.listdir(g)):
            os.symlink(real, to)
            return
        for g in groups:
            here = os.path.normpath(os.path.join(to, os.path.relpath(g, real)))
            os.mkdir(here)
            for n in os.listdir(g):
                p = os.path.join(g, n)
                if p not in groups and not n.startswith((".cache", ".vite")):
                    mine = ours(p)
                    os.symlink(os.path.relpath(os.path.join(copy, mine), here) if mine else os.path.realpath(p) if n[0] != "." else p, os.path.join(here, n))

    def copy(self, dst, files=None):
        """Copy the working files. Returns the links that were left out."""
        dst, gone, files = os.path.realpath(dst), [], self.survey() if files is None else files
        if self.under(dst, self.root):
            self.fail("the temporary folder is inside the project; set TMPDIR to somewhere else")
        os.makedirs(dst, exist_ok=True)
        for kind, rel, _ in files:
            src, to = os.path.join(self.root, rel), os.path.join(dst, rel)
            try:
                if kind == "dir":
                    os.mkdir(to)
                elif kind == "file":
                    shutil.copy2(src, to, follow_symlinks=False)
                elif kind == "link":
                    full = os.path.join(os.path.dirname(src), os.readlink(src))
                    text = self._relink(src, os.path.dirname(src)) if self.under(os.path.realpath(src), self.root) or self._via_deps(full) else None
                    gone.append(rel) if text is None else os.symlink(text, to)
            except OSError as e:
                if os.path.lexists(src):  # not just a file that went away meanwhile
                    self.fail(f"cannot copy {rel}: {e.strerror}. Leave it out with --leave-out")
        for kind, rel, _ in files:
            if kind == "deps":
                self._link_deps(rel, dst)
        self.say("Left out # links that point outside the project: ", gone)
        return gone

    def git_copy(self, ref, dst, files=None):
        """Write a git version, submodules included, without touching the user's index. Returns the links that were removed or changed."""
        dst, gone, changed, files = os.path.realpath(dst), [], [], self.git_files(ref) if files is None else files
        if self.under(dst, self.root):
            self.fail("the temporary folder is inside the project; set TMPDIR to somewhere else")
        os.makedirs(dst, exist_ok=True)
        repos = [("", ref)] + [(rel, kind[7:]) for kind, rel, _ in files if kind.startswith("module ")]
        wanted, index = {base: [] for base, _ in repos}, dst + ".index"
        for kind, rel, _ in files:
            if kind == "file":
                base = max((b for b in wanted if not b or self.under(rel, b)), key=len)
                wanted[base].append(rel[len(base):].lstrip(os.sep))
        for base, version in repos:
            home, to = os.path.join(self.root, base), os.path.join(dst, base)
            os.makedirs(to, exist_ok=True)
            env = {"GIT_DIR": self._git("rev-parse", "--absolute-git-dir", cwd=home).rstrip("\n"), "GIT_WORK_TREE": to, "GIT_INDEX_FILE": index}
            prefix = self._git("rev-parse", "--show-prefix", cwd=home).rstrip("\n")
            try:
                self._git("read-tree", version + ":" + prefix if prefix else version, cwd=to, **env)
                self._git("checkout-index", "-f", "-z", "--stdin", cwd=to, given=os.fsencode("\0".join(wanted[base])), **env)
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(index)
        for kind, rel, _ in files:
            p = os.path.join(dst, rel)
            if kind == "file" and os.path.islink(p):
                text = self._relink(p, os.path.dirname(os.path.join(self.root, rel)))
                if text != os.readlink(p):
                    os.unlink(p)
                    changed.append(rel)
                    gone.append(rel) if text is None else os.symlink(text, p)
        for kind, rel, _ in self.survey():
            if kind == "deps":
                self._link_deps(rel, dst)
        self.say("Left out # links that point outside the project: ", gone)
        return changed

    # Packages installed in editable mode

    def _sites(self, cmd=""):
        """site-packages folders that the code may import from: the project's own, the active one, those on PATH and those named in the command."""
        if str(cmd) in self.sites:
            return self.sites[str(cmd)]
        roots = {os.path.join(self.root, rel) for kind, rel, _ in (self.deps if self.deps is not None else self.survey()) if kind == "deps"}
        words = cmd if isinstance(cmd, (list, tuple)) else re.split(r"[\s;&|()\"']+", cmd)
        bins = [os.path.dirname(str(w)) for w in words if os.sep in str(w)] + os.environ.get("PATH", "").split(os.pathsep) + [os.path.dirname(sys.executable)]
        roots |= {os.path.dirname(os.path.abspath(b)) for b in bins if os.path.basename(b) == "bin"} | {os.environ.get("VIRTUAL_ENV") or self.root}
        found = {s for r in roots for s in glob.glob(glob.escape(r) + "/lib*/python3*/*-packages")}
        self.sites[str(cmd)] = {os.path.realpath(s) for s in [*found, site.getusersitepackages(), *os.environ.get("PYTHONPATH", "").split(os.pathsep)] if s and os.path.isdir(s)}
        return self.sites[str(cmd)]

    def _editable(self, folder):
        """Folders in the project that this site-packages adds to the import path, relative to the project."""
        out, ours = [], lambda t: os.path.relpath(os.path.realpath(t), self.root) if self.under(os.path.realpath(t), self.root) else None
        refuse = lambda f: self.fail(f"this project is installed in editable mode in {folder} ({os.path.basename(f)}) in a way that would load your real files instead of the copy. "
                                     "Use an environment where it isn't installed with 'pip install -e'")
        for f in sorted(glob.glob(glob.escape(folder) + "/*.pth") + glob.glob(glob.escape(folder) + "/*.egg-link")):
            for line in Path(f).read_text("utf-8", "replace").splitlines()[:1 if f.endswith("-link") else None]:
                line = line.strip()
                if not line.startswith(("import ", "import\t")):
                    rel = ours(os.path.join(folder, line)) if line and line[0] != "#" else None
                    if rel and not self._in_deps(rel):
                        out.append(rel)
                    continue
                for name in set(re.findall(r"[\w-]+", line)):
                    hook = os.path.join(folder, name + ".py")
                    text = Path(hook).read_text("utf-8", "replace") if os.path.isfile(hook) else ""
                    if not any(n in text for n in self.names):
                        continue
                    table = re.search(r"^MAPPING\b[^=\n]*= (\{.*\})$", text, re.M)
                    pairs = re.findall(r"""['"]([\w.]+)['"]: ['"](/[^'"]+)['"]""", table[1]) if table else []
                    if not pairs or "meta_path.insert" in text:  # it runs before the import path, so the copy can't win
                        refuse(hook)
                    for module, place in pairs:
                        tail = os.sep + module.replace(".", os.sep)
                        place = re.sub(r"\.py$", "", place)
                        if ours(place) is not None:
                            out.append(ours(place[:-len(tail)] or "/") if place.endswith(tail) else None)
                            if out[-1] is None:
                                refuse(hook)
        return out

    def _in_deps(self, rel):
        p = Path(self.root, rel)
        return any(self.is_deps(str(x)) for x in (p, *p.parents) if self.under(str(x), self.root) and str(x) != self.root)

    def _imports(self, copy, cmd=""):
        """The same folders in the copy. They must come first on PYTHONPATH, before the ones that lead to the real files."""
        out, copy = [], os.path.realpath(copy)
        for folder in sorted(self._sites(cmd)):
            if folder not in self.sites:
                self.sites[folder] = self._editable(folder)
            for rel in self.sites[folder]:
                p = os.path.normpath(os.path.join(copy, rel))
                if not os.path.isdir(os.path.join(self.root, rel)):
                    continue  # left over from a folder that is gone, so it loads nothing
                if not os.path.isdir(p):
                    self.fail(f"this project is installed in editable mode in {folder}, which would load your real {rel}: the copy has no such folder")
                out += [p] if p not in out else []
        return out

    # The environment

    def _home(self, copy, env):
        """An empty home folder next to the copy. Installed tools and their caches are still found in the real one."""
        real, top = os.path.expanduser("~"), next((t for t in Safety.temps if self.under(copy, t)), None)
        if top is None or self.keep_home:
            return {}
        home = os.path.join(top, ".home") if copy == top else copy + ".home"
        if self.git_user is None:
            r = subprocess.run(["git", "config", "--global", "--get-regexp", r"^(user\.(name|email)|init\.defaultbranch)$"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) if shutil.which("git") else None
            lines = os.fsdecode(r.stdout).splitlines() if r else []
            self.git_user = "".join("[{0}]\n\t{1} = \"{2}\"\n".format(*k.split(".", 1), v.replace("\\", "\\\\").replace('"', '\\"')) for k, _, v in (x.partition(" ") for x in lines))

        own_config = env.get("GIT_CONFIG_GLOBAL") if os.path.isfile(env.get("GIT_CONFIG_GLOBAL", "")) else None

        def fill():
            for n in (".config", ".cache", ".local/share", ".local/state"):
                os.makedirs(os.path.join(home, n), exist_ok=True)
            Path(home, ".gitconfig").write_text(self.git_user)
            if own_config:
                shutil.copyfile(own_config, home + "/.gitconfig-global")
            for n in (".tool-versions", ".python-version", ".node-version"):
                if os.path.isfile(os.path.join(real, n)):
                    shutil.copy(os.path.join(real, n), home)
            if os.path.isdir(os.path.join(real, ".m2/repository")):
                os.makedirs(os.path.join(home, ".m2"), exist_ok=True)
                if not os.path.lexists(os.path.join(home, ".m2/repository")):
                    os.symlink(os.path.join(real, ".m2/repository"), os.path.join(home, ".m2/repository"))

        Safety.homes[home] = fill  # start() uses it again when a script has thrown the folder away between runs
        fill()
        tools = {**{k: os.path.join(real, v) for k, v in self.TOOLS.items()}, "PYTHONUSERBASE": site.getuserbase()}
        out = {k: v for k, v in tools.items() if k not in env and v and os.path.isdir(v)}
        if own_config:
            out["GIT_CONFIG_GLOBAL"] = home + "/.gitconfig-global"
        for k in [k for k in env if k.startswith("XDG_")]:
            del env[k]
        return {**out, "HOME": home, "XDG_CONFIG_HOME": home + "/.config", "XDG_CACHE_HOME": home + "/.cache", "XDG_DATA_HOME": home + "/.local/share", "XDG_STATE_HOME": home + "/.local/state",
                "GIT_CEILING_DIRECTORIES": os.path.dirname(top)}

    def rewrite(self, text, copy):
        """Point every full path into the project at the copy."""
        copy = os.path.realpath(copy)
        for name in sorted(self.names, key=len, reverse=True):
            text = re.sub(r"(?:(?<![\w.~-])|(?<=-[A-Z]))" + re.escape(name) + r"(?=$|[/:;,\s\"'?&#=)\]])", lambda m: copy, text)
        parts = re.split(r"([:;,\s\"'=]+)", text)
        for i, x in enumerate(parts):
            if x.startswith("/") and x.strip("/"):
                path = "/" + x.lstrip("/")
                real = os.path.realpath(path)
                if self.under(real, self.root) and not self.under(path, copy):
                    parts[i] = x[:len(x) - len(path)] + os.path.normpath(os.path.join(copy, os.path.relpath(real, self.root)))
        return "".join(parts)

    def _why_drop(self, name, value, copy):
        """'login', 'file' or None. value already points at the copy where it can."""
        words = [w.upper() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]
        if name in ("PWD", "OLDPWD", "_") or not value:
            return None
        url, home = self.DATA_URL.match(value), os.path.realpath(copy)
        path = url[1] if url else value
        full = os.path.join(self.root, path)
        rooted = "/" + path  # file:///x is a full path; sqlite:///x is not, but some tools read it as one
        outside = lambda p: not self.under(os.path.realpath(p), self.root) and not self.under(os.path.normpath(p), home)
        if url and path not in ("", ":memory:"):
            return "file" if outside(full) or path.count("/") and os.path.isdir(os.path.dirname(rooted)) and outside(rooted) else None
        if self.GIT.match(name) or self.LOGIN.search(value):
            return "login"
        number = re.match(r"(?i)(?:[-+]?\d+(?:\.\d+)?|true|false|yes|no|on|off)$", value)
        secret = self.WORDS & set(words) or self.GLUED.search(name.upper())
        if secret and not (number and words[-1:] and words[-1] not in self.WORDS - {"TOKENS"} and not self.GLUED.search(words[-1])):
            return "login"
        service = self.SERVICES & set(words[:1]) or re.match(r"PG[A-Z]+$", name.upper()) or re.search(r"(^|_)(DATABASE|REDIS|MONGO|POSTGRES|MYSQL)[A-Z]*_UR[LI]$", name.upper())
        if service and not number and words[-1] not in ("REGION", "BUNDLE") and not url:
            return "login"
        return "file" if self.DATA.search(value) and os.path.isfile(full) and outside(full) else None

    def env(self, copy, cwd=None, **more):
        """The environment for code that runs in this copy."""
        cwd, env, fresh = str(cwd or copy), {}, {}
        for k, v in {**os.environ, **self.given}.items():
            new = self.rewrite(v, copy)
            why = None if k in self.given or k in self.keep else self._why_drop(k, new, copy)
            if why:
                fresh[k] = why
            elif k != "OLDPWD":
                env[k] = new
        fresh = {k: v for k, v in fresh.items() if k not in self.dropped}
        self.dropped.update(fresh)
        if fresh:
            self._say_dropped(fresh)
        inside = os.path.realpath(copy) != self.root
        path = [*(self._imports(copy) if inside else []), cwd, os.path.join(cwd, "src")]
        env.update(self._home(os.path.realpath(copy), env) if inside else {})
        path += [x for x in env.get("PYTHONPATH", "").split(os.pathsep) if x and x not in path]
        if inside and (self.deps is None or "UV_PROJECT_ENVIRONMENT" in env or any(os.path.basename(rel) != "node_modules" for _, rel, _ in self.deps)):
            env["UV_NO_SYNC"] = "1"  # 'uv run' would otherwise point the real environment at the copy
        env.update((k, self.rewrite(v, copy)) for k, v in self.given.items())
        return {**env, "PYTHONPATH": os.pathsep.join(path), "PYTHONDONTWRITEBYTECODE": "1", "PWD": cwd, **({"NOBLUFF_COPY": os.path.realpath(copy)} if inside else {}), **more}

    def _say_dropped(self, fresh):
        """One line, naming only what the project's own code reads. missing() finds the ones that matter to a failure."""
        used, count = sorted(self._used(fresh)), f"{len(fresh)} variable{'s' * (len(fresh) > 1)}"
        if self.show_env:
            self.say("Not passed to the code being run: ", [k for k in fresh if fresh[k] == "login"], " (--keep-env NAME passes one on)")
            self.say("Not passed on, because they name real files outside the project: ", [k for k in fresh if fresh[k] == "file"], " (--env NAME=VALUE sets a test file)")
        more = "" if self.show_env else f" ({count} left out in all; --show-env lists them)"
        if used:
            names = ", ".join(used[:5]) + (f" and {len(used) - 5} more" if len(used) > 5 else "")
            self.say("", [names], (" is used by this project and was left out. " if len(used) == 1 else " are used by this project and were left out. ") + self.hint.replace("{name}", used[0]) + more)
        elif not self.show_env:
            print(f"Left out {count} that may be logins or name real data (--show-env lists them)", file=sys.stderr, flush=True)

    def _used(self, names):
        """The names that the project's own code mentions; in tests, only where they are read. A quick text search that gives up after two seconds."""
        found, end = set(), time.monotonic() + 2
        read = re.compile(rb"(?:environ\w*|getenv|process\.env|\bENV|LookupEnv)[^\w\n]{0,4}(?:get|fetch|pop)?[^\w\n]{0,4}(\w+)")
        search = re.compile(rb"(?<![A-Za-z0-9_])(?:" + b"|".join(re.escape(os.fsencode(n)) for n in names) + rb")(?![A-Za-z0-9_])")
        for folder, dirs, files in os.walk(self.root):
            tests = any(self.TESTS.match(x) for x in os.path.relpath(folder, self.root).split(os.sep))
            dirs[:] = [d for d in dirs if d not in self.SKIP and d.lower() not in self.ASIDE and not self.CI.search(d) and not self.is_deps(os.path.join(folder, d))]
            for n in files:
                p = os.path.join(folder, n)
                if self.CI.search(n):
                    continue
                if time.monotonic() > end:
                    return found
                with contextlib.suppress(OSError):
                    if os.path.isfile(p) and os.path.getsize(p) < 10 ** 6 and not self.ENV_FILE.match(n):
                        with open(p, "rb") as f:
                            text = f.read()
                            seen = {os.fsdecode(m) for m in search.findall(text)}
                            if seen and (tests or self.TEST_FILE.search(n)):
                                seen &= {os.fsdecode(m) for m in read.findall(text)}
                            found |= seen
        return found

    def missing(self, *texts):
        """Variables that were left out and that the output names. If a run failed or proved something, it could not check."""
        return sorted(n for n in self.dropped if any(re.search(r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])", t or "") for t in texts))

    # Running

    @staticmethod
    def _stop_now():
        """Kill what is running and remove the copies. Doesn't wait for the processes: the interrupted code may be doing that."""
        for p in list(Safety.running):
            Safety._kill(p)
        Safety._strays(Safety.temps)
        time.sleep(0.05 * bool(Safety.running and Safety.ends))
        Safety._ends()
        for t in list(Safety.temps):
            Safety._remove(t)

    @staticmethod
    def _strays(places):
        """On Linux, also kill processes that left their group but still have a copy in their environment."""
        for e in glob.glob("/proc/[0-9]*/environ") if places else []:
            with contextlib.suppress(OSError, ValueError):
                pid = int(e.split("/")[2])
                with open(e, "rb") as f:
                    text = f.read()
                if pid != os.getpid() and any(os.fsencode(x) + b"/" in text for x in places):
                    os.kill(pid, signal.SIGKILL)

    @staticmethod
    def at_end(function):
        Safety.ends.append(function)

    @staticmethod
    def _ends():
        while Safety.ends:
            with contextlib.suppress(Exception):
                Safety.ends.pop()()

    @staticmethod
    def _watch():
        """Python runs signal handlers in the main thread, which may be asleep, waiting for another thread. So a thread listens too."""
        if Safety.watching:
            return
        Safety.watching = True
        r, w = os.pipe()
        os.set_blocking(w, False)
        signal.set_wakeup_fd(w, warn_on_full_buffer=False)

        def listen():
            while True:
                for number in os.read(r, 1):
                    if number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP) and signal.getsignal(number) == Safety._signal:
                        Safety._signal(number, None)

        def forked():
            with contextlib.suppress(ValueError):  # a child must not wake its parent's thread
                signal.set_wakeup_fd(-1)

        os.register_at_fork(after_in_child=forked)
        threading.Thread(target=listen, daemon=True).start()

    @staticmethod
    def _signal(number, _frame):
        if Safety.starting == threading.get_ident():  # a process is being started; start() finishes this
            Safety.pending = number
            return
        if not Safety.once.acquire(False):  # another thread is already stopping everything and will end this process
            while Safety.stopping != threading.get_ident():
                time.sleep(1)
            return
        Safety.stopping = threading.get_ident()
        with contextlib.suppress(ValueError):  # only the main thread may do this
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(s, signal.SIG_IGN)
        Safety.lock.acquire(timeout=5)  # held until exit, so that no other thread starts anything
        Safety._stop_now()
        with contextlib.suppress(Exception):
            print("stopped; the temporary copies were removed", file=sys.stderr, flush=True)
            sys.stdout.flush()
        os._exit(2)

    @staticmethod
    def _remove(path):
        def unlock(_func, p, _error):
            for x in (os.path.dirname(p), p):
                with contextlib.suppress(OSError):
                    if not os.path.islink(x) and Safety.under(x, str(path)):
                        os.chmod(x, 0o700)
        for _ in range(4):  # a killed process may still have been writing
            shutil.rmtree(path, onerror=unlock)
            if not os.path.lexists(path):
                break
            time.sleep(0.05)
        if path in Safety.temps:
            Safety.temps.remove(path)

    @contextlib.contextmanager
    def temp(self, prefix="nobluff-"):
        path = os.path.join(os.path.realpath(tempfile.gettempdir()), prefix + secrets.token_hex(6))
        if self.under(path, self.root):
            self.fail("the temporary folder is inside the project; set TMPDIR to somewhere else")
        Safety.temps.append(path)
        try:
            os.mkdir(path, 0o700)
            yield Path(path)
        finally:
            for p in list(Safety.running):
                if self.under(str(p.place), path):
                    Safety.stop(p)
            Safety._strays([path])
            if Safety.temps == [path]:
                Safety._ends()
            self._remove(path)

    PREFIX = r"""^\s*(?:\S*sh\s+-\w*c\s+)?["']?(?:\w+=\S*\s+)*(?:(?:sudo|exec|time|env|command|corepack|(?:uv|poetry|pdm|pipenv)\s+run)\s+)*"""
    OPTS = r"(?:\s+(?:--(?:prefix|cwd|dir|filter|workspace|project|directory)|-[CwF])\s+\S+|\s+-\S+)*"
    NODE_INSTALL = re.compile(PREFIX + r"(?:\S*/)?(?:(?:npm|pnpm|yarn|bun)" + OPTS + r"\s+(?:ci|clean-install|install|i|add|update|upgrade|up|remove|rm|uninstall|prune|dedupe)(?=[\s\"')]|$)|yarn(?:\s+--\S+)*[\s\"')]*$)")
    PY_INSTALL = re.compile(PREFIX + r"(\S*/)?(?:(?:pip[\d.]*|python[\d.]*\s+-m\s+pip|uv\s+pip)" + OPTS + r"\s+(?:install|uninstall|sync)|uv" + OPTS + r"\s+(?:sync|add|remove)"
                            r"|poetry" + OPTS + r"\s+(?:install|add|update|remove|sync)|pdm" + OPTS + r"\s+(?:install|sync|add|update|remove)|pipenv" + OPTS + r"\s+(?:install|sync|update|uninstall))(?=[\s\"')]|$)")

    def _refuse_install(self, cmd, cwd, env):
        """Stop a command that installs into packages which the copy only links to."""
        here = os.path.realpath(cwd)
        top = next((t for t in Safety.temps if self.under(here, t)), None)
        if top is None:
            return
        text = cmd if isinstance(cmd, str) else " ".join(map(str, cmd))
        places = [here] + [os.path.normpath(os.path.join(here, x)) for x in re.findall(r"(?:\bcd|--prefix|--cwd|--dir|--directory|--project|\s-C)[\s=]+[\"']?([^\s;&|\"')]+)", text)]
        places += [str(p) for x in places for p in Path(x).parents if self.under(str(p), top)]
        away = lambda p: os.path.isdir(p) and not self.under(os.path.realpath(p), top)

        def shared(name, test):
            """Whether one of the folders holds packages that lead out of the copy."""
            for x in places:
                for n in os.listdir(x) if os.path.isdir(x) else []:
                    p = os.path.join(x, n)
                    if (n == name if name else test(p)) and (away(p) or name and any(away(os.path.join(p, k)) for k in os.listdir(p))):
                        return True
            return False

        for part in re.split(r"&&|\|\||[;|&\n(]", text) if isinstance(cmd, str) else [text]:
            python = self.PY_INSTALL.match(part)
            if self.NODE_INSTALL.match(part):
                bad = shared("node_modules", None)
            elif python and not re.search(r"\s(?:--target|-t|--dry-run|--root)\b", part):
                tool = os.path.dirname(os.path.normpath(os.path.join(here, python[1]))) if python[1] else ""
                if tool and os.path.isfile(os.path.join(tool, "pyvenv.cfg")):
                    bad = away(tool)
                else:
                    bad = away(env.get("VIRTUAL_ENV") or here) or shared(None, lambda p: os.path.isfile(os.path.join(p, "pyvenv.cfg")))
            else:
                continue
            if bad:
                self.fail(f"'{part.strip()}' would change your real packages, which the copy shares. Install them yourself first, then leave that out of the command")

    @staticmethod
    def start(cmd, cwd, env, **options):
        """Start a process in a group of its own. The caller must call stop()."""
        if Safety.current:
            Safety.current._refuse_install(cmd, cwd, env)
        if env.get("HOME") in Safety.homes and not os.path.isdir(env["HOME"]):
            Safety.homes[env["HOME"]]()
        with Safety.lock:
            Safety.starting = threading.get_ident()
            try:
                p = subprocess.Popen(cmd, cwd=str(cwd), env={**env, "PWD": str(cwd)}, shell=isinstance(cmd, str), start_new_session=True,
                                     **{"stdin": subprocess.DEVNULL, **options})
                p.place = os.path.realpath(cwd)
                Safety.running.append(p)
            finally:
                Safety.starting = None
                if Safety.pending:
                    Safety._signal(Safety.pending, None)
        return p

    @staticmethod
    def _kill(p):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGKILL)

    @staticmethod
    def stop(p):
        """Kill a process and everything it started."""
        Safety._kill(p)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(5)
        if p in Safety.running:
            Safety.running.remove(p)

    def run(self, cmd, cwd, env, timeout, merge=True, given=None):
        """(exit code, output, error output). The code is None after a timeout and 127 when the program can't be started."""
        if isinstance(self, Safety) and self.under(os.path.realpath(cwd), self.root) is False and "PYTHONPATH" in env:
            copy = next((t for t in Safety.temps if self.under(os.path.realpath(cwd), t)), None)
            top = os.path.realpath(env.get("NOBLUFF_COPY") or cwd)
            more = self._imports(top, cmd) if copy else []
            env = {**env, "PYTHONPATH": os.pathsep.join(dict.fromkeys([*more, *env["PYTHONPATH"].split(os.pathsep)]))}
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as feed:
            feed.write(given or b"")
            feed.seek(0)
            try:
                p = self.start(cmd, cwd, env, stdin=feed, stdout=out, stderr=out if merge else err)
            except OSError as e:
                return 127, f"cannot start {cmd if isinstance(cmd, str) else cmd[0]}: {e.strerror}", ""
            late = threading.Event()

            def end():
                if p.returncode is None:
                    late.set()
                    self._kill(p)

            timer = threading.Timer(timeout, end)  # p.wait(timeout) would poll, which slows many short commands
            timer.daemon = True
            timer.start()
            try:
                code = p.wait()
            finally:
                timer.cancel()
                self.stop(p)
            code = None if late.is_set() and code == -signal.SIGKILL else code
            texts = []
            for f in (out, err):
                f.seek(0)
                texts.append(f.read().decode("utf-8", "replace"))
            return (code, *texts)
# --- end nobluff safety ---

KINDS = ["reverse", "random", "hash", "tz", "locale", "date", "cwd", "leftover", "load", "alone", "rerun"]
LOADING = " (loading the file)"

# Shared by both helpers: event log, and the date shift when freezegun is the tool.
COMMON = '''
import json, os
CFG = json.load(open(os.environ["NOBLUFF_CFG"]))
def emit(**k):
    with open(CFG["log"], "a") as f:
        f.write(json.dumps(k) + "\\n")
def shift_date():
    if CFG.get("freeze"):
        from freezegun import freeze_time
        freeze_time(CFG["freeze"], tick=True).start()
def arrange(items, key):
    want = CFG.get("order")
    if want is None:
        return list(items)
    pos = {}
    for n, i in enumerate(want):
        pos.setdefault(i, n)
    if CFG.get("only"):
        items = [i for i in items if key(i) in pos]
    return sorted(items, key=lambda i: pos.get(key(i), len(pos)))
'''

PYTEST_PLUGIN = COMMON + '''
import pytest
def pytest_sessionstart(session):
    shift_date()
@pytest.hookimpl(hookwrapper=True)
def pytest_collection_modifyitems(config, items):
    yield
    items[:] = arrange(items, lambda i: i.nodeid)
GONE = {"n": 0, "marks": {}}
PLAIN = {"parametrize", "usefixtures", "skip", "skipif", "xfail", "filterwarnings"}
def pytest_deselected(items):
    GONE["n"] += len(items)
    for i in items:
        for m in {m.name for m in i.iter_markers()} - PLAIN:
            GONE["marks"][m] = GONE["marks"].get(m, 0) + 1
def pytest_collection_finish(session):
    if GONE["n"]:
        o = session.config.option
        emit(e="deselected", n=GONE["n"], marks=GONE["marks"], m=getattr(o, "markexpr", "") or "", k=getattr(o, "keyword", "") or "")
    ini = getattr(session.config, "inipath", None) or getattr(session.config, "inifile", None)
    emit(e="ini", path=str(ini) if ini else None)
    for i in session.items:
        parts = i.nodeid.split("[")[0].split("::")
        emit(e="test", id=i.nodeid, file=parts[0], group=parts[:-1], line=(i.location[1] or 0) + 1)
    emit(e="collected")
def text(rep):
    crash = getattr(rep.longrepr, "reprcrash", None)
    if crash:
        return "%s (%s:%s)" % (crash.message.splitlines()[0] if crash.message else "", os.path.basename(crash.path), crash.lineno)
    lines = [x for x in str(rep.longrepr or "").splitlines() if x.strip()]
    return lines[-1].strip() if lines else ""
def pytest_collectreport(report):
    if report.failed:
        emit(e="unloaded", id=report.nodeid or "suite", msg=text(report))
def pytest_runtest_logstart(nodeid, location):
    emit(e="start", id=nodeid)
def pytest_runtest_logreport(report):
    if hasattr(report, "wasxfail"):
        s = "skip"
    else:
        s = {"passed": "pass", "skipped": "skip"}.get(report.outcome, "fail")
    emit(e="res", id=report.nodeid, when=report.when, s=s, msg=text(report) if s == "fail" else "")
def pytest_runtest_logfinish(nodeid, location):
    emit(e="end", id=nodeid)
'''

UNITTEST_RUNNER = COMMON + '''
import inspect, sys, unittest
sys.path.pop(0)
def flat(s):
    for t in s:
        if isinstance(t, unittest.TestSuite):
            yield from flat(t)
        else:
            yield t
def bad(t):
    return type(t).__name__ in ("_FailedTest", "ModuleImportFailure", "LoadTestsFailure")
def discover():
    tried = [[os.path.join(CFG["root"], t) for t in CFG["targets"]]] if CFG["targets"] else [[CFG["root"]]]
    if not CFG["targets"]:
        tried += [[os.path.join(CFG["root"], d)] for d in ("tests", "test")]
    for starts in tried:
        found, tops = [], []
        for s in starts:
            if not os.path.exists(s):
                continue
            folder, pat = (s, "test*.py") if os.path.isdir(s) else os.path.split(s)
            top = folder
            while os.path.exists(os.path.join(top, "__init__.py")) and top != CFG["root"]:
                top = os.path.dirname(top)
            found += flat(unittest.TestLoader().discover(folder, pat, top))
            tops.append(top)
        if found:
            return found, tops
    return [], []
class Result(unittest.TestResult):
    def note(self, t, s, err=None):
        msg = ""
        if err:
            lines = str(err[1]).strip().splitlines()
            tb, at = err[2], ""
            while tb:
                f = tb.tb_frame.f_code.co_filename
                if "unittest" not in f:
                    at = " (%s:%s)" % (os.path.basename(f), tb.tb_lineno)
                tb = tb.tb_next
            msg = err[0].__name__ + ": " + (lines[0] if lines else "") + at
        ident = t.id()
        if ident.startswith(("setUpClass (", "setUpModule (", "tearDownClass (", "tearDownModule (")):
            where = ident.split("(", 1)[1].rstrip(")")
            for u in TESTS:
                if u.id().startswith(where + "."):
                    emit(e="res", id=u.id(), when="setup", s=s, msg=ident.split(" ")[0] + ": " + msg)
            return
        emit(e="res", id=ident, when="call", s=s, msg=msg)
    def startTest(self, t):
        super().startTest(t); emit(e="start", id=t.id())
    def stopTest(self, t):
        super().stopTest(t); emit(e="end", id=t.id())
    def addSuccess(self, t): self.note(t, "pass")
    def addFailure(self, t, e): self.note(t, "fail", e)
    def addError(self, t, e): self.note(t, "fail", e)
    def addSkip(self, t, r): self.note(t, "skip")
    def addExpectedFailure(self, t, e): self.note(t, "skip")
    def addUnexpectedSuccess(self, t): self.note(t, "skip")
    def addSubTest(self, t, sub, e):
        if e: self.note(t, "fail", e)
shift_date()
tests = None
if CFG.get("only"):
    sys.path[:0] = CFG["tops"]
    tests = list(flat(unittest.TestLoader().loadTestsFromNames(CFG["order"])))
    if [t.id() for t in tests] != CFG["order"]:
        tests = None
if tests is None:
    tests, tops = discover()
    emit(e="tops", tops=[os.path.relpath(t, CFG["root"]) for t in tops])
for t in tests:
    if bad(t):
        why = str(getattr(t, "_exception", "")).strip().splitlines()
        emit(e="unloaded", id=t.id().split("_FailedTest.")[-1], msg=why[-1] if why else "import failed")
TESTS = arrange([t for t in tests if not bad(t)], lambda t: t.id())
for t in TESTS:
    try:
        f = os.path.relpath(inspect.getsourcefile(type(t)), CFG["root"])
        line = inspect.getsourcelines(getattr(type(t), t._testMethodName))[1]
    except Exception:
        f, line = "", 0
    emit(e="test", id=t.id(), file=f, group=[type(t).__module__, type(t).__qualname__], line=line)
emit(e="collected")
r = Result()
unittest.TestSuite(TESTS).run(r)
sys.exit(0 if r.wasSuccessful() else 1)
'''


class CannotCheck(Exception):
    pass


def say(m):
    print(m, file=sys.stderr, flush=True)


def fisher(a, n, b, m):
    """Chance of a or more hits in the first group if both groups share one rate."""
    k = a + b
    return sum(math.comb(n, i) * math.comb(m, k - i) for i in range(a, min(n, k) + 1) if k - i <= m) / math.comb(n + m, k)


def ceiling(n):
    return min(100, round(300 / n))


class Run:
    def __init__(self):
        self.tests, self.res, self.unloaded, self.deselected = {}, {}, {}, None
        self.collected = self.timed_out = False
        self.ini, self.tops, self.code, self.out, self.secs = None, [], None, "", 0.0

    def status(self, t):
        if t in self.res:
            return self.res[t][0]
        if t.endswith(LOADING) and self.collected:
            return "pass"
        return None

    def msg(self, t):
        return self.res.get(t, ("", ""))[1]


class Lab:
    """Runs one configuration of the suite in a fresh copy."""

    def __init__(self, a, tmp, safe):
        self.a, self.tmp, self.root = a, tmp, Path(a.root).resolve()
        self.end = time.time() + a.budget
        self.start = time.time()
        self.limit = min(a.timeout, a.budget)
        self.runs, self.ini, self.tops, self.base_files = 0, None, [], []
        self.helpers = tmp / "helpers"
        self.helpers.mkdir()
        (self.helpers / "nobluff_flaky_plugin.py").write_text(PYTEST_PLUGIN)
        (self.helpers / "nobluff_flaky_unittest.py").write_text(UNITTEST_RUNNER)
        self.box, self.proj = tmp / "box", tmp / "box" / self.root.name
        self.date_tool = None
        self.safe, self.files, self.linked = safe, [], []
        for kind, rel, size in safe.survey():
            parts = rel.split(os.sep)
            at = next((i for i, n in enumerate(parts) if n in a.link), None)
            if at is None:
                self.files.append((kind, rel, size))
            elif os.sep.join(parts[:at + 1]) not in self.linked:
                self.linked.append(os.sep.join(parts[:at + 1]))
        safe.check_size([(self.files, 1)])
        self.fresh()
        self.base_env = safe.env(self.proj)
        for n in self.linked:
            print(f"Linked, not copied: {n}. A test that writes there changes your real files")

    def room(self, share=1.0, need=0.0):
        return time.time() + need < self.start + self.a.budget * share

    def fresh(self):
        shutil.rmtree(self.box, ignore_errors=True)
        if self.box.exists():
            subprocess.run(["chmod", "-R", "u+rwx", str(self.box)], stderr=subprocess.DEVNULL)
            shutil.rmtree(self.box, ignore_errors=True)
        (self.box / "tmp").mkdir(parents=True, exist_ok=True)
        (self.box / "elsewhere").mkdir(exist_ok=True)
        self.safe.copy(self.proj, self.files)
        for rel in self.linked:
            os.symlink(self.root / rel, self.safe.target(self.proj, rel))

    def env(self, extra):
        env = {**self.base_env, "PYTHONHASHSEED": "0", "TMPDIR": str(self.box / "tmp")}
        env["PYTHONPATH"] += os.pathsep + str(self.helpers)
        env.update(extra)
        return env

    def spawn(self, cmd, cwd, env, load=False):
        """Returns exit code (None on timeout) and the end of the output."""
        busy, p = [], None
        out = self.tmp / "output.txt"
        begin = time.time()
        try:
            if load:
                spin = f"import time\ne=time.time()+{self.limit + 5}\nwhile time.time()<e: pass"
                for _ in range(min(64, 2 * (os.cpu_count() or 2))):
                    busy.append(Safety.start([sys.executable, "-I", "-c", spin], self.tmp, dict(os.environ)))
                time.sleep(0.2)
            with open(out, "wb") as f:
                p = Safety.start(cmd, cwd, env, stdout=f, stderr=subprocess.STDOUT)
                try:
                    code = p.wait(timeout=self.limit)
                except subprocess.TimeoutExpired:
                    code = None
        except OSError as e:
            raise CannotCheck(f"could not start {cmd[0]}: {e.strerror}")
        finally:
            for b in busy:
                Safety.stop(b)
            if p:
                Safety.stop(p)  # also ends servers a test left behind
        self.runs += 1
        with open(out, "rb") as f:
            f.seek(max(0, os.path.getsize(out) - 3000))
            text = f.read().decode("utf-8", "replace")
        self.told(text)
        return code, text, time.time() - begin

    def told(self, *texts):
        """A test without the settings it needs says nothing about flakiness."""
        names = self.safe.missing(*texts)
        if names:
            raise CannotCheck(f"the tests' output names {', '.join(names)}, which was left out, so results mean nothing. Pass a test value: --env {names[0]}=test")

    def dated(self, cmd, when):
        return ["faketime", "-f", "@" + when, *cmd] if when and self.date_tool == "faketime" else cmd

    def run(self, order=None, only=False, env=None, cwd=False, twice=False, load=False, date=None, keep=False, plain=False):
        """plain=True passes test names on the command line, as a person would."""
        if not keep:
            self.fresh()
        if twice:
            self.run(order=order, only=only)
            return self.run(order=order, only=only, keep=True)
        a, log = self.a, self.tmp / "log.jsonl"
        log.write_text("")
        cfg = {"log": str(log), "order": None if plain and a.runner == "pytest" else order, "only": only, "root": str(self.proj), "targets": a.targets,
               "tops": [str(self.proj / t) for t in self.tops], "freeze": date if self.date_tool == "freezegun" else None}
        (self.tmp / "cfg.json").write_text(json.dumps(cfg))
        e = self.env({**(env or {}), "NOBLUFF_CFG": str(self.tmp / "cfg.json")})
        if a.runner == "pytest":
            if plain:
                args = list(order)
            elif only:
                args = list(dict.fromkeys(t.split("::")[0] for t in order))
            elif cwd:
                args = a.targets or self.base_files
            else:
                args = a.targets
            if cwd:
                args = [str(self.proj / x) for x in args]
            cmd = [a.python, "-m", "pytest", "-q", "--tb=short", "-p", "nobluff_flaky_plugin", "-p", "no:randomly", "--maxfail=0",
                   "--continue-on-collection-errors", f"--rootdir={self.proj}", *(["-n0"] if a.xdist else [])]
            if cwd and self.ini:
                cmd += ["-c", str(self.proj / self.ini)]
            cmd += [*([] if a.mark is None else ["-m", a.mark]), *args]
        else:
            cmd = [a.python, str(self.helpers / "nobluff_flaky_unittest.py")]
        r = Run()
        r.code, r.out, r.secs = self.spawn(self.dated(cmd, date), self.box / "elsewhere" if cwd else self.proj, e, load)
        r.timed_out = r.code is None
        live = {}
        for line in log.read_text().splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            k = d["e"]
            if k == "test":
                r.tests[d["id"]] = d
            elif k == "collected":
                r.collected = True
            elif k == "ini" and d["path"]:
                try:
                    r.ini = str(Path(d["path"]).resolve().relative_to(self.proj.resolve()))
                except ValueError:
                    pass
            elif k == "deselected":
                r.deselected = d
            elif k == "tops":
                r.tops = d["tops"]
            elif k == "unloaded":
                r.unloaded[d["id"]] = d["msg"]
                r.res[d["id"] + LOADING] = ("fail", d["msg"])
            elif k == "start":
                live[d["id"]] = 1
            elif k == "end":
                live.pop(d["id"], None)
            elif k == "res":
                was = r.res.get(d["id"])
                # Any failed phase, subtest or hidden retry counts as a failure.
                if was is None or d["s"] == "fail" and was[0] != "fail" or d["s"] == "skip" and was[0] == "pass":
                    r.res[d["id"]] = (d["s"], d["msg"])
        for t in live:
            r.res[t] = ("fail", f"still running when the {self.limit:.0f}s limit hit" if r.timed_out else f"the test process died here (exit {r.code})")
        self.told(*(msg for _, msg in r.res.values()))
        return r


def shuffled(tests, seed):
    """Shuffle files, then classes, then tests, so class and module setup still runs once."""
    rng = random.Random(seed)
    files = {}
    for t, d in tests.items():
        files.setdefault(d["group"][0], {}).setdefault(tuple(d["group"]), []).append(t)
    out, names = [], list(files)
    rng.shuffle(names)
    for f in names:
        groups = list(files[f].values())
        rng.shuffle(groups)
        for g in groups:
            rng.shuffle(g)
            out += g
    return out


def pick_locales(env):
    now = (env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or "C")
    norm = lambda s: s.lower().replace("-", "")
    try:
        have = subprocess.run(["locale", "-a"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode("latin-1").split()
    except OSError:
        have = []
    foreign = [x for lang in ("de_DE", "fr_FR", "tr_TR", "es_ES", "pt_BR", "ru_RU") for x in have if x.startswith(lang) and "utf" in x.lower()]
    picks = foreign[:1] + [x for x in foreign if x.startswith("tr_TR")][:1]
    picks += [x for x in ("C",) if norm(now) not in ("c", "posix")]
    if not picks:
        picks = [x for x in have if norm(x) in ("c.utf8", "en_us.utf8")][:1]
    picks = [x for x in dict.fromkeys(picks) if norm(x) != norm(now)]
    return picks, "" if foreign else "no non-English locale is installed, so decimal commas and foreign month names"


def pick_dates():
    now = datetime.datetime.now()
    y = now.year + (0 if calendar.isleap(now.year) and now.month < 2 else 1)
    while not calendar.isleap(y):
        y += 1
    f = "%Y-%m-%d %H:%M:%S"
    return [datetime.datetime(y, 2, 29, 12).strftime(f), datetime.datetime(now.year, 12, 31, 23, 30).strftime(f),
            (now + datetime.timedelta(days=400)).strftime(f)]


def find_date_tool(a):
    if shutil.which("faketime"):
        r = subprocess.run(["faketime", "-f", "@2001-05-05 12:00:00", a.python, "-c", "import time;print(time.localtime().tm_year)"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if r.stdout.strip() == b"2001":
            return "faketime"
    if a.runner != "command" and has(a.python, "freezegun"):
        return "freezegun"
    return None


def has(python, module):
    try:
        return subprocess.run([python, "-c", f"import importlib.util as u, sys; sys.exit(u.find_spec('{module}') is None)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd="/").returncode == 0
    except OSError:
        raise CannotCheck(f"cannot run {python}")


def variations(a, lab, tests):
    """Each entry is (kind, what a reader sees, arguments for Lab.run). Also returns what cannot be tried."""
    out, missed = [], []
    want = lambda k: k in a.kinds
    n = a.vary
    if want("reverse") and len(tests) > 1:
        out.append(("order", "reversed order", {"order": list(reversed(list(tests)))}))
    if want("random") and len(tests) > 1:
        out += [("order", f"random order {s}", {"order": shuffled(tests, s)}) for s in range(1, n + 1)]
    out_env, miss_env = env_variations(a, lab)
    out += out_env
    missed += miss_env
    if want("cwd"):
        out.append(("cwd", "another current directory", {"cwd": True}))
    if want("leftover"):
        out.append(("leftover", "a second run in the same folder", {"twice": True}))
    if want("load"):
        out += [("load", "heavy CPU load", {"load": True})] * n
    return out, missed


def offsets(zone):
    """Seconds from UTC in January and July. None means this machine's own zone."""
    old = os.environ.get("TZ")
    try:
        if zone:
            os.environ["TZ"] = zone
        time.tzset()
        y = time.gmtime().tm_year
        return [time.localtime(calendar.timegm((y, m, 15, 0, 0, 0))).tm_gmtoff for m in (1, 7)]
    finally:
        os.environ.pop("TZ", None)
        if old is not None:
            os.environ["TZ"] = old
        time.tzset()


NAMES = {"order": "test order", "load": "CPU load", "tz": "time zones", "leftover": "leftover files", "hash": "hash seeds",
         "date": "dates", "cwd": "another folder", "locale": "locales", "alone": "tests alone"}
COST = {"leftover": 2, "load": 3}  # times a normal run


def turns(plan):
    """One of every kind first, then the rest, taking kinds in turn."""
    by = {k: [p for p in plan if p[0] == k] for k in NAMES}
    rounds = [[v[i] for v in by.values() if i < len(v)] for i in range(max(map(len, by.values())))]
    return (rounds[0] if rounds else []), [p for x in rounds[1:] for p in x]


def out_of_time(skipped, tried):
    """Readable entries for 'Not tried' from the [(kind, ...)] that never got a turn."""
    ran = {k for k, _ in tried}
    n = {}
    for p in skipped:
        n[p[0]] = n.get(p[0], 0) + 1
    return [f"{NAMES[k]} (out of time)" if k not in ran else f"{c} more of: {NAMES[k]} (out of time)" for k, c in n.items()]


def env_variations(a, lab):
    out, missed = [], []
    if "hash" in a.kinds:
        out += [("hash", f"PYTHONHASHSEED={s}", {"env": {"PYTHONHASHSEED": str(s)}}) for s in range(1, 2 * a.vary + 1)]
    if "tz" in a.kinds:
        if any(Path(p, "Pacific/Kiritimati").exists() for p in ("/usr/share/zoneinfo", "/var/db/timezone/zoneinfo", "/usr/share/lib/zoneinfo")):
            zones = ["UTC", "Pacific/Kiritimati", "Pacific/Pago_Pago", "Asia/Kolkata", "America/St_Johns"]
        else:
            zones = ["UTC", "XXX-14", "XXX11"]
        here = offsets(None)
        zones = [z for z in zones if offsets(z) != here][:4]
        out += [("tz", f"TZ={z}", {"env": {"TZ": z}}) for z in zones]
    if "locale" in a.kinds:
        picks, gap = pick_locales(os.environ)
        out += [("locale", f"LC_ALL={x}", {"env": {"LC_ALL": x}}) for x in picks]
        if gap:
            missed.append(f"foreign locales ({gap} were not tested)")
    if "date" in a.kinds:
        lab.date_tool = find_date_tool(a)
        if lab.date_tool:
            out += [("date", f"the date {d}", {"date": d}) for d in pick_dates()]
        else:
            missed.append("other dates (needs faketime" + ("" if a.runner == "command" else ", or freezegun in the project's Python") + ")")
    return out, missed


def ddmin(items, test):
    """Smallest sublist, in order, for which test() is still true. None if the budget ran out."""
    n = 2
    while len(items) >= 2:
        size = math.ceil(len(items) / n)
        parts = [items[i:i + size] for i in range(0, len(items), size)]
        tries = parts + ([[x for x in items if x not in set(p)] for p in parts] if len(parts) > 2 else [])
        for i, c in enumerate(tries):
            got = test(c)
            if got is None:
                return None
            if got:
                items, n = c, (2 if i < len(parts) else max(n - 1, 2))
                break
        else:
            if n >= len(items):
                break
            n = min(len(items), n * 2)
    return items


CLUES = [
    ("unseeded randomness", r"\brandom\.(?!seed\b|Random\([^)])\w+\(|\buuid4\(|\bnp\.random\.(?!seed\b|default_rng\([^)])|\bsecrets\."),
    ("a fixed wait or time limit", r"(?<![\w.])(?:time\.|asyncio\.)?sleep\(|\b(?:wait|wait_for|join|get|acquire|result)\([^)]*\btimeout\s*=|(?<![\w.])(?:time\.)?(?:perf_counter|monotonic)(?:_ns)?\("),
    ("threads or async work", r"\bThread\(|Executor\(|\bcreate_task\(|\bgather\("),
    ("the real clock", r"\b(?:datetime|date|timezone|arrow|pendulum)\.(?:now|today|utcnow)\(|(?<![\w.])time\.time(?:_ns)?\("),
    ("network or a fixed port", r"\brequests\.\w+\(|\burlopen\(|\.bind\(|\.connect\("),
    ("shared process state", r"\bos\.environ\[[^]]+\]\s*=[^=]|\bos\.environ\.(?:update|setdefault|pop)\(|\bos\.chdir\(|\bsys\.path\.\w+\(|\bsetlocale\("),
]
FAKE = re.compile(r"fake|mock|stub|dummy|frozen", re.I)
STRING = re.compile(r""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'""")
SET_ORDER, SHARED = "set order", "shared module state"
RARE = "rare, cause not found"
MUTATORS = {"append", "add", "update", "pop", "clear", "setdefault", "extend", "remove", "insert", "discard", "popitem"}
COMMON_METHODS = {n for t in (dict, list, set, str, bytes) for n in dir(t)} | {"close", "open", "read", "write", "run"}
FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def root_name(n):
    while isinstance(n, (ast.Attribute, ast.Subscript)):
        n = n.value
    return n.id if isinstance(n, ast.Name) else None


class Scan:
    """Reads test code, and the project functions it calls directly, for things that often make tests flaky."""

    def __init__(self, root):
        self.root, self.files, self.defs = root, {}, {}
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in Safety.SKIP and not Safety.is_deps(os.path.join(d, x))]
            for n in names:
                if n.endswith(".py") and len(self.files) < 3000:
                    self.load(os.path.relpath(os.path.join(d, n), root))

    def load(self, rel):
        try:
            src = (self.root / rel).read_text("utf-8")
            tree = ast.parse(src)
        except (OSError, ValueError, SyntaxError, RecursionError):
            return
        imported, state = set(), set()
        owner = {id(m): c.name for c in ast.walk(tree) if isinstance(c, ast.ClassDef) for m in c.body}
        for n in ast.walk(tree):
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                imported |= {(x.asname or x.name).split(".")[0] for x in n.names}
            elif isinstance(n, FUNCS):
                if not FAKE.search(owner.get(id(n), "")):  # a fake clock is the cure, not the cause
                    self.defs.setdefault(n.name, []).append((rel, n))
            elif isinstance(n, ast.ClassDef):
                self.defs.setdefault(n.name, []).extend((rel, m) for m in n.body
                                                            if isinstance(m, FUNCS) and m.name == "__init__" and not FAKE.search(n.name))
        for n in tree.body:
            for t in n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []:
                if isinstance(t, ast.Name):
                    state.add(t.id)
        self.files[rel] = {"tree": tree, "lines": src.splitlines(), "imported": imported, "state": state}

    def find(self, name, rel):
        """A definition in the same file, or the only one in the project. Anything else is a guess."""
        every = self.defs.get(name, [])
        here = [x for x in every if x[0] == rel]
        return here[0] if here else every[0] if len(every) == 1 else None

    def text(self, rel, node):
        return "\n".join(self.files[rel]["lines"][node.lineno - 1:node.end_lineno])

    def cleanup(self, rel, node):
        """Source of everything a function runs to put things back."""
        nodes = list(ast.walk(node))
        parts = [n for x in nodes if isinstance(x, ast.Try) for n in x.finalbody]
        gives = [x.lineno for x in nodes if isinstance(x, (ast.Yield, ast.YieldFrom))]
        if gives:
            parts += [x for x in nodes if isinstance(x, ast.stmt) and x.lineno > min(gives)]
        parts += [x for x in nodes if isinstance(x, ast.Call) and getattr(x.func, "attr", "") in ("addCleanup", "addfinalizer", "addClassCleanup")]
        parts += [x for x in nodes if isinstance(x, ast.Call) and root_name(x.func) in ("monkeypatch", "patch", "mock")]
        out = [self.text(rel, x) for x in parts]
        for x in parts:
            for n in ast.walk(x):  # helpers named there, such as restore_env
                name = n.id if isinstance(n, ast.Name) else ""
                hit = self.find(name, rel) if name else None
                if hit and hit[1] is not node:
                    out.append(self.text(*hit))
        return "\n".join(out)

    def inside(self, rel, node, undone=""):
        """[(line, kind)] for one function. undone is code that puts state back."""
        f, out = self.files[rel], {}
        nodes = list(ast.walk(node))
        prose = {n for x in nodes if isinstance(x, ast.Constant) and isinstance(x.value, str) for n in range(x.lineno, x.end_lineno + 1) if x.end_lineno > x.lineno}
        body = f["lines"][node.lineno - 1:node.end_lineno]
        whole = "\n".join(body)
        seeded = re.search(r"\brandom\.seed\(", whole)
        frozen = re.search(r"freeze_time|time_machine", whole)
        local = {x.id for x in nodes if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)} | {x.arg for x in nodes if isinstance(x, ast.arg)}
        for i, line in enumerate(body, node.lineno):
            if i in prose:
                continue
            line = STRING.sub('""', line).split("#")[0]
            for kind, pat in CLUES:
                m = re.search(pat, line)
                if not m or seeded and kind == CLUES[0][0] or frozen and kind == "the real clock" or m.group().split(".")[0] in local:
                    continue
                if kind == "shared process state":
                    what = re.search(r"environ|chdir|sys\.path|setlocale", m.group()).group()
                    if what in undone or what == "environ" and re.search(r"(?:set|del)env\(", undone) or what == "sys.path" and "syspath_prepend" in undone:
                        continue
                out.setdefault(i, kind)
                break
        shared = {n for x in nodes if isinstance(x, ast.Global) for n in x.names}
        outer = (f["imported"] | f["state"]) - (local - shared)
        sets = {t.id for x in nodes if isinstance(x, ast.Assign) and self.is_set(x.value, ()) for t in x.targets if isinstance(t, ast.Name)}
        for x in nodes:
            hit = None
            if isinstance(x, (ast.Attribute, ast.Subscript)) and isinstance(x.ctx, (ast.Store, ast.Del)) and root_name(x) in outer:
                hit = SHARED
            elif isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store) and x.id in shared:
                hit = SHARED
            elif isinstance(x, ast.Call):
                fn = x.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                if x.args and name in ("join", "list", "tuple", "iter", "enumerate") and self.is_set(x.args[0], sets):
                    hit = SET_ORDER
                elif isinstance(fn, ast.Attribute) and name in MUTATORS and root_name(fn) in outer \
                        and (isinstance(fn.value, (ast.Attribute, ast.Subscript)) or root_name(fn) in f["state"]):
                    hit = SHARED
            elif isinstance(x, ast.For) and self.is_set(x.iter, sets):
                hit = SET_ORDER
            if hit == SHARED:
                name = x.id if isinstance(x, ast.Name) else root_name(x.func if isinstance(x, ast.Call) else x)
                # os and sys are covered above, where setenv and friends are understood
                if name in ("os", "sys") or re.search(rf"\b{re.escape(name)}\b", undone):
                    continue
            if hit:
                out.setdefault(x.lineno, hit)
        return sorted(out.items())

    @staticmethod
    def is_set(n, names):
        return isinstance(n, (ast.Set, ast.SetComp)) or isinstance(n, ast.Name) and n.id in names \
            or isinstance(n, ast.Call) and getattr(n.func, "id", "") in ("set", "frozenset")

    def clues(self, d):
        """What stands out in one test and one call deep. Pointers, not verdicts."""
        rel = (d or {}).get("file", "")
        if rel not in self.files:
            return []
        tree = self.files[rel]["tree"]
        near = [n for n in ast.walk(tree) if isinstance(n, FUNCS)
                and min([n.lineno] + [x.lineno for x in n.decorator_list]) <= d["line"] <= n.end_lineno]
        if not near:
            return []
        node = min(near, key=lambda n: n.end_lineno - n.lineno)
        places = [(rel, node)]
        for cls in ast.walk(tree):
            if isinstance(cls, ast.ClassDef) and node in cls.body:
                places += [(rel, m) for m in cls.body if isinstance(m, FUNCS) and m.name in ("setUp", "setup_method")]
        wanted = [x.arg for x in node.args.args if x.arg != "self"]  # pytest fixtures
        for c in ast.walk(node):
            if isinstance(c, ast.Call):
                if isinstance(c.func, ast.Name):
                    wanted.append(c.func.id)
                elif isinstance(c.func, ast.Attribute) and c.func.attr not in COMMON_METHODS:
                    wanted.append(c.func.attr)
        places += [x for x in (self.find(w, rel) for w in dict.fromkeys(wanted)) if x]
        undo = [self.cleanup(r, n) for r, n in places]
        for cls in ast.walk(tree):
            if isinstance(cls, ast.ClassDef) and node in cls.body:
                undo += [self.text(rel, m) for m in cls.body if isinstance(m, FUNCS) and m.name in ("tearDown", "teardown_method")]
        undo = "\n".join(undo)
        out = {}
        for r, n in places:
            for line, kind in self.inside(r, n, undo):
                out.setdefault((r, line), {"kind": kind, "where": f"{r}:{line}", "code": self.files[r]["lines"][line - 1].strip()[:90]})
        rank = [k for k, _ in CLUES[:3]] + [SET_ORDER] + [k for k, _ in CLUES[3:]] + [SHARED]
        return sorted(out.values(), key=lambda c: rank.index(c["kind"]))


def as_text(cs, n=3):
    return [f"{c['where']} {c['kind']}: {c['code']}" for c in cs[:n]]


def machine_zone():
    name = os.environ.get("TZ") or ""
    if not name:
        link = os.path.realpath("/etc/localtime")
        name = link.split("zoneinfo/")[-1] if "zoneinfo/" in link else time.tzname[0]
    off = time.strftime("%z")
    return f"{name} (UTC{off[:3]}:{off[3:]})"


def short(tried):
    """One line from [(kind, label)]."""
    n = {}
    for k, _ in tried:
        n[k] = n.get(k, 0) + 1
    word = {"order": "other order", "hash": "hash seed", "tz": "time zone", "locale": "locale", "date": "date"}
    fixed = {"cwd": "another folder", "leftover": "leftover files", "load": "CPU load"}
    parts = [f"{c} {word[k]}{'s' if c > 1 else ''}" if k in word else fixed[k] for k, c in n.items() if k in word or k in fixed]
    return ", ".join(parts + [label for k, label in tried if k in ("alone", "rerun")]) or "nothing beyond identical runs"


class Hunt:
    def __init__(self, a, lab):
        self.a, self.lab = a, lab
        self.base, self.alone, self.found, self.missed, self.tried = [], {}, [], [], []
        self.polluters, self.seeds, self.closer, self.loops = [], {}, [], []
        self.scan = Scan(lab.root)

    def counts(self, t, runs):
        s = [r.status(t) for r in runs]
        return s.count("fail"), s.count("fail") + s.count("pass")

    def look(self, t):
        return as_text(self.scan.clues(self.base[0].tests.get(t)))

    def shown(self):
        py = self.a.python
        return "python3" if py == sys.executable else (os.path.relpath(py, self.lab.root) if str(py).startswith(str(self.lab.root)) else py)

    def command(self, ids, env=None):
        a, shown = self.a, self.shown()
        env = dict(env or {})
        path = [t for t in self.lab.tops if t != "."] if a.runner == "unittest" else []
        if (self.lab.root / "src").is_dir():
            path.append("src")
        if path:
            env["PYTHONPATH"] = ":".join(dict.fromkeys(path))
        pre = "".join(f"{k}={shlex.quote(v)} " for k, v in env.items())
        if a.runner == "pytest":
            return f"{pre}{shown} -m pytest -p no:randomly " + ("" if a.mark is None else f"-m {shlex.quote(a.mark)} ") + " ".join(shlex.quote(i) for i in ids or a.targets)
        return f"{pre}{shown} -m unittest " + (" ".join(shlex.quote(i) for i in ids) if ids else " ".join(["discover", *(["-s", a.targets[0]] if a.targets else [])]))

    def left_out(self):
        """Tests the project's own settings deselected, and how to run them."""
        d = self.base[0].deselected
        if not d:
            return None
        named = [m for m in sorted(d["marks"], key=lambda m: -d["marks"][m]) if re.search(rf"\b{re.escape(m)}\b", d["m"])]
        marks = named or sorted(d["marks"], key=lambda m: -d["marks"][m])[:3]
        by = " and ".join(x for x in (f'-m "{d["m"]}"' if d["m"] else "", f'-k "{d["k"]}"' if d["k"] else "") if x) or "a plugin or conftest"
        out = {"count": d["n"], "by": by, "markers": {m: d["marks"][m] for m in marks}, "command": None}
        if d["m"] and marks:
            expr = " or ".join(marks)
            out["command"] = f"{self.shown()} -m pytest -m {shlex.quote(expr)}" + "".join(" " + shlex.quote(t) for t in self.a.targets)
            out["hunt"] = f"--mark {shlex.quote(expr)}"
        return out

    def add(self, t, why, detail, runs, repro=None, confirmed=None, look=None, soft=False):
        msg = next((r.msg(t) for r in runs if r.msg(t)), "")
        self.found.append({"test": t, "why": why, "detail": detail, "error": msg[:240], "reproduce": repro,
                           "reproduced": confirmed, "worth_a_look": look or [], "counts_as_problem": not soft})

    def baseline(self):
        a, lab = self.a, self.lab
        self.phase(f"normal runs: 3 of {a.runs} to start with")
        first = lab.run()
        if first.timed_out:
            stuck = [t for t, (s, m) in first.res.items() if "still running" in m]
            raise CannotCheck(f"the suite did not finish in {lab.limit:.0f}s" + (f"; it was in {stuck[0]}" if stuck else "")
                              + ". Raise --timeout and --budget, or name fewer tests")
        if not first.tests:
            tail = "\n".join(first.out.strip().splitlines()[-12:])
            why = "; ".join(f"{k}: {v}" for k, v in list(first.unloaded.items())[:3])
            if first.deselected:
                why += f"{first.deselected['n']} were deselected, by -m \"{first.deselected['m']}\" or similar; try --mark"
            raise CannotCheck("no tests ran" + (f"; {why}" if why else "") + (f"\n{tail}" if tail else ""))
        lab.limit = min(lab.limit, max(60, first.secs * 10))
        lab.ini, lab.tops = first.ini, first.tops
        lab.base_files = list(dict.fromkeys(d["file"] for d in first.tests.values()))
        self.base.append(first)
        self.base += self.more(2, {}, 0.6)
        if len(self.base) < 3:
            raise CannotCheck(f"only {len(self.base)} normal runs fit in the {a.budget}s budget; raise --budget or name fewer tests")

    def phase(self, m):
        say(f"[{max(0, self.lab.end - time.time()):.0f}s left] {m}")

    def pick(self):
        every = set().union(*(r.res for r in self.base))
        self.ids = {t for t in every if not self.a.test or re.search(self.a.test, t)}

    def more(self, n, conf, share=1.0):
        out = []
        for _ in range(n):
            if not self.lab.room(share, self.base[0].secs if self.base else 0):
                break
            out.append(self.lab.run(**conf))
        return out

    def explore(self):
        """Every kind of variation gets one turn before any gets a second. Returns {test: {kind: (label, conf, run)}}."""
        a, lab = self.a, self.lab
        tests = self.base[0].tests
        plan, gaps = variations(a, lab, tests)
        self.missed += gaps
        self.odd, self.control = {}, None
        self.kinds = [k for k in NAMES if k in a.kinds or k == "order" and {"reverse", "random"} & set(a.kinds)]
        if len(tests) < 2:
            self.kinds = [k for k in self.kinds if k not in ("order", "alone")]
        first, rest = turns(plan)
        todo = [t for t in tests if t in self.ids] if "alone" in self.kinds else []
        step = max(1, len(todo) // 5)
        todo = todo[::step][:5] + [t for i, t in enumerate(todo) if i % step or i >= 5 * step]
        limit = min(len(todo), a.alone)
        if first or limit:
            self.phase(f"first turn: {len(first)} kinds of variation once each" + (f", {min(5, limit)} tests alone" if limit else ""))
        skipped = self.turn(first, 0.85)
        done = self.solo(todo[:min(5, limit)], 0.85)
        if len(self.base) < a.runs:
            self.phase(f"normal runs: up to {a.runs - len(self.base)} more")
            self.base += self.more(a.runs - len(self.base), {}, 0.55)
            self.pick()
        if len(self.base) < a.runs:
            self.missed.append(f"{a.runs - len(self.base)} of the {a.runs} normal runs (out of time)")
        if rest or done < limit:
            self.phase(f"second turn: up to {len(rest)} more variations" + (f", {limit - done} more tests alone" if limit > done else ""))
        skipped += self.turn(rest, 0.7)
        late = [t for t in todo[done:] if t in self.odd] + [t for t in todo[done:] if t not in self.odd]
        done += self.solo(late[:limit - done], 0.75)
        if done:
            self.tried.append(("alone", f"{done} test{'s' if done > 1 else ''} alone"))
        self.missed += out_of_time(skipped, self.tried)
        if done < len(todo):
            self.missed.append(f"{len(todo) - done} of {len(todo)} tests alone ({'--alone limit' if done >= a.alone else 'out of time'})")
        return self.odd

    def turn(self, plan, share):
        """Run each variation once and note changed results. Returns those there was no time for."""
        lab, skipped = self.lab, []
        for kind, label, conf in plan:
            if not lab.room(share, self.base[0].secs * COST.get(kind, 1)):
                skipped.append((kind, label))
                continue
            r = lab.run(**conf)
            if not r.collected and not r.res:
                tail = r.out.strip().splitlines()
                self.missed.append(f"{label} (the test runner would not start: {tail[-1][:120] if tail else 'no output'})")
                continue
            self.tried.append((kind, label))
            if kind == "hash":
                self.seeds[label.split("=")[1]] = r
            changed = {t for t in self.ids | {u + LOADING for u in r.unloaded} if self.differs(t, r)}
            if kind == "date" and changed:
                changed -= self.tool_trouble()
            for t in changed:
                self.odd.setdefault(t, {}).setdefault(kind, (label, conf, r))
                self.ids.add(t)
        return skipped

    def differs(self, t, r):
        s, usual = r.status(t), self.normal(t)
        return s in ("pass", "fail") and usual in ("pass", "fail") and s != usual

    def tool_trouble(self):
        """Tests that change under the date tool even when it shows today's date."""
        if self.control is None:
            r = self.lab.run(date=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            self.control = {t for t in self.ids if self.differs(t, r)}
            names = sorted(self.control)
            if names:
                self.missed.append(f"other dates for {', '.join(names[:3])}{f' and {len(names) - 3} more' if len(names) > 3 else ''}"
                                   f" (the result differed under {self.lab.date_tool} even at today's date)")
        return self.control

    def solo(self, tests, share):
        done = 0
        for t in tests:
            if not self.lab.room(share):
                break
            r = self.lab.run(order=[t], only=True)
            self.alone[t] = [r]
            done += 1
            if self.differs(t, r):
                self.odd.setdefault(t, {}).setdefault("order", ("on its own", {"order": [t], "only": True}, r))
        return done

    def normal(self, t):
        """The steady baseline result, 'mixed', or None when there is nothing to compare."""
        seen = {r.status(t) for r in self.base} & {"pass", "fail"}
        return "mixed" if len(seen) == 2 else next(iter(seen), None)

    def hunt(self):
        a = self.a
        self.baseline()
        self.pick()
        if not self.ids:
            raise CannotCheck(f"no test matches --test {a.test!r}")
        odd = self.explore()

        # Repeat each surprising setting, and the normal one, to tell a cause from bad luck.
        chosen, confirm = {}, {}
        for t, kinds in odd.items():
            for kind, (label, conf, r) in kinds.items():
                chosen.setdefault((kind, label), [conf, r, set()])[2].add(t)
        if odd:
            self.phase(f"repeating {len(chosen)} settings that changed {len(odd)} tests, then finding causes")
            self.base += self.more(a.confirm, {}, 0.95)
        for key, (conf, r, ts) in chosen.items():
            confirm[key] = self.more(a.confirm, conf, 0.95)
            if conf.get("only"):
                self.alone.setdefault(conf["order"][0], []).extend(confirm[key])

        for t in sorted(self.ids):
            f, n = self.counts(t, self.base)
            if self.normal(t) == "mixed":
                self.unsteady(t, f, n)
                continue
            real = False
            for kind, (label, conf, r) in odd.get(t, {}).items():
                again = confirm[(kind, label)]
                bad = self.normal(t) == "fail"
                hits, tries = self.counts(t, again)
                hits = tries - hits if bad else hits
                turn = "passed" if bad else "failed"
                rest = f"{turn} {hits + 1} of {tries + 1} runs with {label}; {'failed' if bad else 'passed'} all {n} normal runs"
                if tries and hits and fisher(hits, tries, 0, n) < 0.05:
                    real = True
                    self.explain(t, kind, label, conf, r, bad, rest)
                elif hits or not tries:
                    real = True
                    self.add(t, "not settled", rest + (". Too few repeats to blame it" if tries else ". No time left to repeat it"), [r, *again],
                             self.how(t, kind, conf, bad), None, self.look(t))
                elif not real and len(odd[t]) == 1:
                    real = True
                    self.add(t, RARE, rest + ". It did not happen again, so the setting is probably not the cause",
                             [r], self.how(t, kind, conf, bad), None, self.look(t))
            if t in odd and not real:
                self.add(t, RARE, "changed result under several settings but never twice under the same one",
                         [x[2] for x in odd[t].values()], look=self.look(t))
            if t not in odd and self.normal(t) == "fail":
                self.add(t, "BROKEN", f"failed all {n} normal runs and every variation tried. This is not flaky. Re-running will not help",
                         self.base, None if t.endswith(LOADING) else self.command([t]))

        self.closer_look()

    def unsteady(self, t, f, n):
        solo, tries = self.counts(t, self.alone.get(t, []))
        rate = f / n
        loops = math.ceil(math.log(0.05) / math.log(1 - rate))
        more = " It also failed alone." if solo else ""
        self.add(t, "random or timing", f"failed {f} of {n} identical runs, so nothing we changed is needed to make it fail.{more}", self.base,
                 f"for i in $(seq {loops}); do {self.command([t])} || break; done", None, self.look(t))

    def how(self, t, kind, conf, bad):
        """The command for a result that isn't settled, or that needs a person to run it."""
        if t.endswith(LOADING):
            return None
        only = lambda k: f"run this script with --only {k} --test {shlex.quote(re.escape(t))}"
        if kind == "load":
            return "busy machine needed; " + only("load")
        if bad:  # it fails as it is; the setting made it pass
            return self.command([t])
        if kind == "cwd":
            return self.elsewhere(t)
        if kind == "leftover":
            return f"{self.command([t])}  # twice in the same folder"
        if kind == "date":
            return only("date")
        if kind == "order":
            order = conf.get("order") or [t]
            ids = order[:order.index(t) + 1] if t in order else [t]
            return self.command(ids) if len(ids) <= 20 else only("reverse,random")
        return self.command([t], conf.get("env"))

    def elsewhere(self, t):
        """Run one test from another folder, with the project still importable."""
        a, lab, shown = self.a, self.lab, self.shown()
        shown = '"$root"/' + shlex.quote(shown) if os.sep in shown and not os.path.isabs(shown) else shlex.quote(shown)
        path = ":".join('"$root"' + ("" if x == "." else "/" + shlex.quote(x)) for x in dict.fromkeys([".", "src", *(lab.tops if a.runner == "unittest" else [])]))
        if a.runner == "pytest":
            run = "pytest -p no:randomly --rootdir=\"$root\" " + (f'-c "$root"/{shlex.quote(lab.ini)} ' if lab.ini else "") + \
                ("" if a.mark is None else f"-m {shlex.quote(a.mark)} ") + '"$root"/' + shlex.quote(t)
        else:
            run = "unittest " + shlex.quote(t)
        return f"root=$PWD; (cd /tmp && PYTHONPATH={path} {shown} -m {run})"

    def explain(self, t, kind, label, conf, r, bad, rest):
        lab = self.lab
        look = self.look(t)
        if t.endswith(LOADING):
            return self.add(t, kind, rest, [r, *self.base])
        if kind == "order":
            return self.order(t, label, conf, r, bad)
        if kind == "load":
            return self.add(t, "timing (CPU load)", rest, [r], "busy machine needed; run this script with --only load --test " + shlex.quote(re.escape(t)), None, look)
        if kind == "cwd":
            return self.add(t, "current directory", rest + ". Harmless if everyone runs it from the project root", [r, *self.base], self.how(t, kind, conf, bad), None, look, soft=True)
        if kind == "leftover":
            c = {"twice": True, "order": [t], "only": True}
            ok = lab.room() and lab.run(**c).status(t) == "fail"
            return self.add(t, "leftover files", rest + ". Something it needs clean is still there from the last run", [r],
                            f"{self.command([t] if ok else [])}  # twice in the same folder", ok, look)
        if kind == "date":
            when = conf["date"]
            tool = "faketime" if lab.date_tool == "faketime" else "freezegun"
            cmd = f"faketime {shlex.quote(when)} {self.command([t])}" if tool == "faketime" else f'wrap the test in freezegun.freeze_time("{when}")'
            return self.add(t, "date", rest + f" (clock moved with {tool})", [r, *self.base], None if bad else cmd, None, look)
        env = {"PYTHONHASHSEED": "0"} if bad and kind == "hash" else {} if bad else conf["env"]
        ok = lab.room() and lab.run(order=[t], only=True, env=env, plain=True).status(t) == "fail"
        if kind == "hash":
            rest += self.share(t, ok)
        name = {"hash": "hash order (set or dict-key order)", "tz": "time zone", "locale": "locale"}[kind]
        self.add(t, name, rest, [r, *self.base], self.command([t] if ok else [], env), ok, look)

    def share(self, t, alone):
        """How often a real run, which picks its own hash seed, would fail."""
        seen = {k: r.status(t) for k, r in self.seeds.items()}
        seen["0"] = self.normal(t)
        for seed in range(1, self.a.seeds):
            if alone and str(seed) not in seen and self.lab.room(0.9):
                seen[str(seed)] = self.lab.run(order=[t], only=True, env={"PYTHONHASHSEED": str(seed)}).status(t)
        got = [x for x in seen.values() if x in ("pass", "fail")]
        k = got.count("fail")
        return f". Failed with {k} of {len(got)} seeds tried, so expect roughly {round(100 * k / len(got))}% of ordinary runs to fail, since Python picks a new seed each time"

    def closer_look(self):
        """Tests that never failed but contain something that often makes tests flaky. Rerun just those, many times."""
        a, lab = self.a, self.lab
        done = {x["test"] for x in self.found if x["counts_as_problem"]}
        for t in self.base[0].tests:
            if t in self.ids and t not in done and self.normal(t) == "pass":
                cs = self.scan.clues(self.base[0].tests[t])
                if cs:
                    self.closer.append({"test": t, "kinds": sorted({c["kind"] for c in cs}), "clues": as_text(cs), "more_runs": 0, "more_seeds": 0})
        by_set = [x for x in self.closer if SET_ORDER in x["kinds"]]
        by_luck = [x for x in self.closer if set(x["kinds"]) - {SET_ORDER, SHARED, "shared process state"}]
        for y in self.found:  # one odd failure is worth the same rerun, to get a rate
            if y["why"] in (RARE, "not settled") and not y["test"].endswith(LOADING):
                by_luck.append({"test": y["test"], "kinds": [], "clues": y["worth_a_look"], "earlier": y})
        for group, seeded in ((by_luck, False), (by_set, True)):
            if group:
                self.loops.append(self.loop(group, seeded))
        if "rerun" not in a.kinds or not a.rerun or not self.loops:
            return
        self.phase(f"reruns: up to {a.rerun} of {len(by_luck) + len(by_set)} tests worth a closer look")
        for group, seeded in ((by_set, True), (by_luck, False)):
            want = min(a.rerun, 30) if seeded else a.rerun
            settled = {y["test"] for y in self.found if y["counts_as_problem"] and y["why"] not in (RARE, "not settled")}
            group = [x for x in group if x["test"] not in settled]
            ids, runs = [x["test"] for x in group], []
            while ids and len(runs) < want and lab.room(0.95, runs[-1][1].secs if runs else 0):
                env = {"PYTHONHASHSEED": str(100 + len(runs))} if seeded else {}
                runs.append((env, lab.run(order=ids, only=True, env=env)))
            if not ids:
                continue
            self.tried.append(("rerun", f"{len(runs)} reruns of {len(ids)} suspect test{'s' if len(ids) > 1 else ''}" + (" with new hash seeds" if seeded else "")))
            if len(runs) < want:
                self.missed.append(f"{want - len(runs)} of {want} reruns of suspect tests (out of time)")
            for x in group:
                self.weigh(x, ids, runs, seeded)

    def weigh(self, x, ids, runs, seeded):
        lab, t = self.lab, x["test"]
        f, n = self.counts(t, [r for _, r in runs])
        earlier = x.get("earlier")
        if not f and earlier:
            earlier["detail"] += f". No failure in {n} more reruns"
            return
        if not f:
            x["more_seeds" if seeded else "more_runs"] = n
            return
        if earlier:
            self.found.remove(earlier)
        else:
            self.closer.remove(x)
        env, r = next((e, r) for e, r in runs if r.status(t) == "fail")
        clean = f"passed all {self.counts(t, self.base)[1]} normal runs of the whole suite" if self.normal(t) == "pass" else "failed all normal runs of the whole suite"
        if f == n:
            return self.add(t, "not settled", f"failed all {n} runs when only the suspect tests ran, but {clean}. Probably order", [r], self.command(ids), None, x["clues"])
        again = [lab.run(order=ids, only=True, env=env).status(t) for _ in range(3) if lab.room()] if seeded else []
        if again and set(again) == {"fail"}:
            ok = lab.room() and lab.run(order=[t], only=True, env=env, plain=True).status(t) == "fail"
            return self.add(t, "hash order (set or dict-key order)", f"failed with {f} of {n} other hash seeds; {clean}, which use seed 0", [r],
                            self.command([t] if ok else ids, env), ok, x["clues"])
        self.add(t, "random or timing", f"failed {f} of {n} reruns with nothing {'but the hash seed ' if seeded else ''}changed; {clean}", [r],
                 f"for i in $(seq {math.ceil(math.log(0.05) / math.log(1 - f / n))}); do {self.command([t])} || break; done", None, x["clues"])

    def loop(self, group, seeded):
        ids = [x["test"] for x in group]
        if len(ids) > 8 and self.a.runner == "pytest":
            ids = list(dict.fromkeys(i.split("::")[0] for i in ids))
        n = self.a.rerun or 100
        return f"for i in $(seq {min(n, 30) if seeded else n}); do {'PYTHONHASHSEED=$i ' if seeded else ''}{self.command(ids)} || break; done"

    def order(self, t, label, conf, r, bad):
        """Find the earlier tests that break this one, or the ones it cannot do without."""
        lab = self.lab
        solo = self.alone.setdefault(t, [])
        while len(solo) < 3 and lab.room():
            solo.append(lab.run(order=[t], only=True))
        f, n = self.counts(t, solo)
        if n == 0 or 0 < f < n:
            return self.add(t, "order", f"result changes with {label}, but alone it failed {f} of {n} runs, so order is not the whole story", [r, *self.base, *solo],
                            self.how(t, "order", conf, bad))
        needs = f == n  # fails alone, so some earlier test must be setting things up
        good = "pass" if needs else "fail"
        # Take any order that gives the opposite of the alone result, and search the tests before this one.
        orders = [list(self.base[0].tests)] if self.normal(t) == good else []
        if r.status(t) == good and conf.get("order") and not conf.get("only"):
            orders.append(conf["order"])
        before = next((o[:o.index(t)] for o in orders if o.index(t)), [])
        memo = {}

        def hit(c):
            k = tuple(c)
            if k not in memo:
                if not lab.room(1.0, 1):
                    return None
                memo[k] = lab.run(order=[*c, t], only=True).status(t) == good
            return memo[k]
        guess = next(([p for p in ps] for ps in self.polluters if set(ps) <= set(before) and hit(ps)), None)
        start = hit(before) if before else False
        small = guess or (ddmin(before, hit) if start else None)
        fact = f"{'fails' if needs else 'passes'} alone ({n} of {n})"
        red = self.normal(t) == "fail"
        usual = f"Always red in the default order ({self.counts(t, self.base)[0]} of {len(self.base)})" if red else \
            "Green in the default order, red " + ("alone or in some orders" if needs else "only in some orders")
        if not small:
            why = "out of time before the search ended" if start is None or start else \
                "no earlier test explains it. Look for state set while other test files are imported"
            return self.add(t, "order", f"{usual}. It {fact}, but {'passes' if needs else 'fails'} in the {'default order' if self.normal(t) == good else label}; {why}",
                            [r, *self.base, *solo], self.command([t]) if needs else self.how(t, "order", conf, bad), True if needs else None)
        if small not in self.polluters:
            self.polluters.append(small)
        checks = [lab.run(order=[*small, t], only=True, plain=True) for _ in range(3) if lab.room()]
        ok = sum(c.status(t) == good for c in checks)
        look = [c for p in small for c in self.look(p)][:3]
        names = " and ".join(small[:3]) + (f" and {len(small) - 3} more" if len(small) > 3 else "")
        if needs:
            self.add(t, "order (needs an earlier test)", f"{usual}. It {fact} and passes after {names}, which sets something up for it", [r, *self.base, *solo],
                     self.command([t]), True, look)
            self.found[-1]["passes_with"] = self.command([*small, t])
        else:
            self.add(t, "order (polluted by an earlier test)", f"{usual}. It {fact} and fails after {names}, which leaves something changed", [r, *self.base, *checks],
                     self.command([*small, t]), bool(checks) and ok == len(checks), look)
        self.found[-1].update(caused_by=small, red_in_default_order=red)


def show(items):
    for x in items:
        tag = "BROKEN" if x["why"] == "BROKEN" else "FLAKY " if x["counts_as_problem"] else "NOTE  "
        print(f"{tag} {x['test']}")
        if tag != "BROKEN":
            print(f"   why: {x['why']}")
        print(f"   seen: {x['detail']}")
        if x["error"]:
            print(f"   error: {x['error']}")
        if x["reproduce"]:
            extra = {True: "  [checked: fails]", False: "  [not confirmed as a command]"}.get(x["reproduced"], "")
            print(f"   reproduce: {x['reproduce']}{extra}")
        if x.get("passes_with"):
            print(f"   passes: {x['passes_with']}")
        for c in x["worth_a_look"]:
            print(f"   worth a look: {c}")
        print()


def confidence(n, what):
    return f"{what} with no failure in {n} runs could still fail up to about {ceiling(n)}% of the time (rule of three, 95% confidence)."


def show_closer(items, loops):
    if not items:
        return
    print("WORTH A CLOSER LOOK: no failure seen, but the code has something that often causes one")
    for x in items[:12]:
        extra = [f"{x['more_runs']} more runs"] if x["more_runs"] else []
        extra += [f"{x['more_seeds']} more hash seeds"] if x["more_seeds"] else []
        print(f"   {x['test']}  [{'no failure in ' + ' or '.join(extra) if extra else 'not rerun' if set(x['kinds']) - {SHARED, 'shared process state'} else 'not rerun: check who else uses this state'}]")
        for c in x["clues"][:2]:
            print(f"      {c}")
    if len(items) > 12:
        print(f"   and {len(items) - 12} more (use --json for all)")
    for c in loops:
        print(f"   rerun just these: {c}")
    print()


def safe_report(path, safe):
    """--json may replace an earlier report, but no other file, and must not follow a link out of the project."""
    p = Path(os.path.abspath(path))
    if ".nobluff" in p.parts:
        safe.state(p)
    if p.is_symlink() or safe.under(str(p), safe.root) and not safe.under(os.path.realpath(p), safe.root):
        raise CannotCheck(f"{path} is a link or leads outside the project, so --json won't write there")
    if p.exists() and (not p.is_file() or p.stat().st_size and not p.read_bytes().startswith(b'{\n "summary"')):
        raise CannotCheck(f"{path} exists and isn't an earlier report; choose another name for --json")


def finish(a, lab, found, tried, missed, conf, head, kinds, closer=(), loops=(), gone=None):
    show(found)
    show_closer(closer, loops)
    print(head)
    print("Tried: " + short(tried))
    if missed:
        print("Not tried: " + "; ".join(missed))
    if gone:
        marks = ", ".join(f"{m}: {n}" for m, n in gone["markers"].items())
        print(f"Never run: {gone['count']} tests deselected by {gone['by']}" + (f" (markers {marks})" if marks else ""))
        if gone["command"]:
            print(f"   include them: {gone['command']}")
            print(f"   hunt in them: this script with {gone['hunt']}")
    print(f"This machine's time zone: {machine_zone()}")
    if a.runner != "command" or re.search(r"py|tox|nox", a.cmd):
        print("Normal runs here fix PYTHONHASHSEED=0. Real runs usually pick a random one.")
    if any("no:randomly" in str(x["reproduce"]) for x in found) or closer and any("no:randomly" in c for c in loops):
        print("-p no:randomly stops the pytest-randomly plugin, if installed, from reshuffling. Without the plugin it does nothing.")
    if conf:
        print(conf)
    ran = {k for k, _ in tried}
    gaps = [NAMES[k] for k in kinds if k not in ran]
    unasked = [NAMES[k] for k in NAMES if k not in kinds and k not in ran and k not in a.no_use]
    bad = sum(x["counts_as_problem"] for x in found)
    code = 1 if bad else 2 if 2 * len(gaps) > len(kinds) else 0
    last = "Could not check: none found, but most kinds of variation never ran" if code == 2 else f"{bad} found" if bad else "None found"
    last += f", {len(gaps)} kind{'' if len(gaps) == 1 else 's'} not tried" + (f" ({', '.join(gaps)})" if gaps else "")
    last += f", {len(unasked)} left out by --only or --skip" if unasked else ""
    last += f", {gone['count']} deselected tests never run" if gone else ""
    if a.json:
        safe_report(a.json, lab.safe)
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps({"summary": head, "findings": found, "closer_look": list(closer), "rerun": list(loops), "tried": [x[1] for x in tried],
                                            "not_tried": missed, "time_zone": machine_zone(), "confidence": conf, "runs": lab.runs,
                                            "deselected": gone, "kinds_not_tried": gaps, "verdict": last}, indent=1))
    print(last + ".")
    return code


def suite(a, lab):
    h = Hunt(a, lab)
    h.hunt()
    base = h.base[0]
    judged = [t for t in h.ids if h.normal(t) and not t.endswith(LOADING)]
    skipped = [t for t in h.ids if h.normal(t) is None]
    drift = [t for t in h.ids if not t.endswith(LOADING) and any(t not in r.tests for r in h.base)]
    if skipped:
        h.missed.append(f"{len(skipped)} skipped or expected-failure test(s), not judged")
    if drift:
        h.missed.append(f"full comparison of {len(drift)} test(s) whose names change between runs, such as {sorted(drift)[0]}")
    flaky = {x["test"] for x in h.found if x["counts_as_problem"] and x["why"] != "BROKEN"}
    broken = {x["test"] for x in h.found if x["why"] == "BROKEN"}
    if not judged and not broken:
        raise CannotCheck("every test was skipped, so nothing was judged")
    calm = set(judged) - flaky - broken
    n = min((h.counts(t, h.base)[1] for t in calm), default=0)
    red = sum(bool(x.get("red_in_default_order")) for x in h.found)
    head = (f"{len(judged)} tests judged over {lab.runs} runs ({a.runner}, {base.secs:.1f}s each): {len(flaky)} flaky"
            + (f" ({red} always red in the default order)" if red else "") + f", {len(broken)} broken"
            + (f", {len(calm)} with no failure in {n} normal runs" if calm else ""))
    h.found.sort(key=lambda x: (not x["counts_as_problem"], x["why"] != "BROKEN", x["why"], x["test"]))
    conf = confidence(n, "A test") if n else ""
    more = [x["more_runs"] for x in h.closer if x["more_runs"]]
    if more:
        conf += f" For the tests rerun {min(more)} more times, up to about {ceiling(n + min(more))}%."
    a.no_use = [] if len(base.tests) > 1 else ["order", "alone"]
    return finish(a, lab, h.found, h.tried, h.missed, conf, head, h.kinds, h.closer, h.loops, h.left_out())


def ran_nothing(out):
    """A test command that says it ran no tests, whatever its exit code was."""
    return bool(re.search(r"\bno tests (?:ran|found|were (?:run|found|executed))|\bRan 0 tests\b|\bcollected 0 items\b|\[no test files\]|\b0 passing\b|\bno tests to run\b", out, re.I)
                and not re.search(r"\b[1-9]\d* (?:passed|failed|passing|failing)\b|\bRan [1-9]\d* tests?\b|^ok\s+\S+\s+(?!.*no tests to run)|^--- (?:PASS|FAIL)", out, re.M))


def generic(a, lab):
    seeded = "{seed}" in a.cmd

    def go(env=None, seed=1, twice=False, load=False, date=None):
        lab.fresh()
        cmd = ["/bin/sh", "-c", lab.safe.rewrite(a.cmd.replace("{seed}", str(seed)), lab.proj)]
        for _ in range(2 if twice else 1):
            code, out, secs = lab.spawn(lab.dated(cmd, date), lab.proj, lab.env(env or {}), load)
        if code in (126, 127):
            raise CannotCheck(f"the command would not start (exit {code}): {out.strip().splitlines()[-1] if out.strip() else a.cmd}")
        return code == 0, out, secs, code

    phase = lambda m: say(f"[{max(0, lab.end - time.time()):.0f}s left] {m}")
    phase(f"normal runs: 3 of {a.runs} to start with")
    base = [go()]
    if base[0][3] is None:
        raise CannotCheck(f"the command did not finish in {lab.limit:.0f}s; raise --timeout and --budget")
    if ran_nothing(base[0][1]):
        raise CannotCheck("the command ran no tests, so there is nothing to judge\n" + "\n".join(base[0][1].strip().splitlines()[-8:]))
    lab.limit = min(lab.limit, max(60, base[0][2] * 10))

    def room(share, kind=""):
        return lab.room(share, base[0][2] * COST.get(kind, 1))
    while len(base) < 3 and room(0.6):
        base.append(go())
    if len(base) < 3:
        raise CannotCheck(f"only {len(base)} normal runs fit in the {a.budget}s budget")
    python = bool(re.search(r"py|tox|nox", a.cmd))
    plan, missed = env_variations(a, lab)
    plan = [p for p in plan if p[0] != "hash" or python]
    if seeded:
        plan += [("order", f"seed {s}", {"seed": s}) for s in range(2, a.vary + 2)]
    else:
        missed.append("test order (put {seed} in --cmd where the runner takes a shuffle seed)")
    if "leftover" in a.kinds:
        plan.append(("leftover", "a second run in the same folder", {"twice": True}))
    if "load" in a.kinds:
        plan.append(("load", "heavy CPU load", {"load": True}))
    rows, tried, skipped = [], [], []

    def turn(todo, share):
        for kind, label, conf in todo:
            if room(share, kind):
                rows.append([kind, label, conf, [go(**conf)]])
                tried.append((kind, label))
            else:
                skipped.append((kind, label))
    first, rest = turns(plan)
    phase(f"first turn: {len(first)} kinds of variation once each")
    turn(first, 0.85)
    phase(f"up to {a.runs - len(base)} more normal runs, {len(rest)} more variations, then repeats")
    while len(base) < a.runs and room(0.55):
        base.append(go())
    if len(base) < a.runs:
        missed.append(f"{a.runs - len(base)} normal runs (out of time)")
    turn(rest, 0.7)
    for _ in range(a.vary - 1):
        for row in rows:
            if room(0.75, row[0]):
                row[3].append(go(**row[2]))
    missed += out_of_time(skipped, tried)
    mixed = len({b[0] for b in base}) > 1
    odd = [r for r in rows if any(x[0] != base[0][0] for x in r[3])]
    if odd and not mixed:
        while len(base) < a.runs + a.confirm and lab.room(0.9, base[0][2]):
            base.append(go())
        for r in odd:
            r[3] += [go(**r[2]) for _ in range(a.confirm) if lab.room(1.0, base[0][2])]
    ok, n = sum(b[0] for b in base), len(base)
    print(f"{ok:>4}/{n:<4} passed  unchanged")
    for _, label, _, rs in rows:
        print(f"{sum(x[0] for x in rs):>4}/{len(rs):<4} passed  {label}")
    print()
    tail = lambda rs: next((x[1].strip().splitlines()[-1][:200] for x in rs if not x[0] and x[1].strip()), "")
    found = []

    def add(why, detail, err, repro=None):
        found.append({"test": a.cmd, "why": why, "detail": detail, "error": err, "reproduce": repro, "reproduced": None, "worth_a_look": [], "counts_as_problem": True})
    if 0 < ok < n:
        add("random or timing", f"failed {n - ok} of {n} identical runs", tail(base))
    else:
        for kind, label, conf, rs in odd:
            shown = a.cmd.replace("{seed}", str(conf.get("seed", 1)))
            if ok and conf.get("env"):
                shown = "env " + " ".join(f"{k}={shlex.quote(v)}" for k, v in conf["env"].items()) + f" sh -c {shlex.quote(shown)}"
            elif ok and kind in ("leftover", "load", "date"):
                shown += f"  # with {label}"
            hits = sum(x[0] != base[0][0] for x in rs)
            sure = fisher(hits, len(rs), 0, n) < 0.05
            add({"tz": "time zone", "hash": "hash order", "load": "timing (CPU load)", "leftover": "leftover files"}.get(kind, kind) if sure else "not settled",
                f"{'failed' if ok else 'passed'} {hits} of {len(rs)} runs with {label}; {'passed' if ok else 'failed'} all {n} unchanged runs", tail(rs if ok else base), shown)
        if not ok and not odd:
            add("BROKEN", f"failed all {n} unchanged runs and every variation tried. This is not flaky. Re-running will not help", tail(base))
    head = f"{lab.runs} runs of the command: " + ("no change in result" if not found else f"{len(found)} finding(s)")
    a.no_use = ["cwd", "alone"] + ([] if python else ["hash"])
    kinds = [k for k in NAMES if k not in a.no_use and (k in a.kinds or k == "order" and {"reverse", "random"} & set(a.kinds))]
    return finish(a, lab, found, tried, missed, confidence(n, "A command") if ok == n and not found else "", head, kinds)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="exit codes: 0 no flaky test found, 1 flaky or broken test found, 2 could not check")
    ap.add_argument("targets", nargs="*", help="test files, folders or pytest node ids (default: the whole suite)")
    ap.add_argument("--test", metavar="REGEX", help="run the whole suite but only judge tests whose name matches")
    ap.add_argument("--cmd", help="any other runner: a shell command to repeat. {seed} is replaced by a shuffle seed")
    ap.add_argument("--mark", metavar="EXPR", help="pytest marker expression, such as stress; replaces a -m in the project's settings")
    ap.add_argument("--runner", choices=["auto", "pytest", "unittest"], default="auto")
    ap.add_argument("--python", help="Python that runs the tests (default: the project's .venv, else this one)")
    ap.add_argument("--root", default=".", help="project folder (default: current)")
    ap.add_argument("--runs", type=int, default=10, help="identical runs to start with (default 10, minimum 3)")
    ap.add_argument("--vary", type=int, default=3, help="runs for each repeated variation (default 3)")
    ap.add_argument("--confirm", type=int, default=4, help="repeats of a setting that changed a result (default 4)")
    ap.add_argument("--alone", type=int, default=100, help="most tests to run alone (default 100)")
    ap.add_argument("--seeds", type=int, default=20, help="hash seeds used to estimate how often a hash-order failure happens (default 20)")
    ap.add_argument("--rerun", type=int, default=100, help="reruns of passing tests whose code looks risky (default 100, if time allows)")
    ap.add_argument("--only", metavar="LIST", help="variations to try, comma separated: " + ",".join(KINDS))
    ap.add_argument("--skip", metavar="LIST", default="", help="variations to leave out")
    ap.add_argument("--link", action="append", default=[], metavar="NAME", help="big folder to link into the copies instead of copying (node_modules and venvs already are)")
    ap.add_argument("--timeout", type=int, default=300, help="seconds for one run (default 300)")
    ap.add_argument("--budget", type=int, default=540, help="seconds for everything (default 540)")
    ap.add_argument("--json", metavar="FILE", help="also write the findings here")
    Safety.options(ap)
    a = ap.parse_args()
    try:
        a.kinds = a.only.split(",") if a.only else list(KINDS)
        wrong = [k for k in a.kinds + [x for x in a.skip.split(",") if x] if k not in KINDS]
        if wrong:
            raise CannotCheck(f"unknown variation {', '.join(wrong)}; choose from {', '.join(KINDS)}")
        a.kinds = [k for k in a.kinds if k not in a.skip.split(",")]
        if a.runs < 3 or a.vary < 1 or a.confirm < 1 or a.alone < 0 or a.rerun < 0 or a.timeout < 1 or a.budget < 1:
            raise CannotCheck("--runs must be 3 or more, and the other numbers positive")
        root = Path(a.root).resolve()
        if not root.is_dir():
            raise CannotCheck(f"no such folder: {a.root}")
        if a.test:
            try:
                re.compile(a.test)
            except re.error as e:
                raise CannotCheck(f"bad --test pattern: {e}")
        for i, t in enumerate(a.targets):
            f = root / t.split("::")[0]
            if not f.exists() or not (root == f.resolve() or root in f.resolve().parents):
                raise CannotCheck(f"no such test file in the project: {t}")
            a.targets[i] = os.path.relpath(f, root) + t[len(t.split("::")[0]):]
        if a.python and os.sep in a.python:
            a.python = os.path.abspath(a.python)
        if not a.python:
            local = [root / v / "bin" / "python" for v in (".venv", "venv")]
            a.python = sys.executable if os.environ.get("VIRTUAL_ENV") else next((str(p) for p in local if p.exists()), sys.executable)
        if a.cmd is not None:
            if not a.cmd.strip() or a.targets or a.test or a.mark is not None:
                raise CannotCheck("--cmd needs a command, and does not take test names, --test or --mark")
            a.runner = "command"
        else:
            pytest = a.runner != "unittest" and has(a.python, "pytest")
            if a.runner == "pytest" and not pytest:
                raise CannotCheck(f"pytest is not installed for {a.python}")
            a.runner = "pytest" if pytest else "unittest"
            if a.runner == "unittest" and any("::" in t for t in a.targets):
                raise CannotCheck("names with :: need pytest; give a file or use --test")
            if a.mark is not None and a.runner != "pytest":
                raise CannotCheck("--mark needs pytest")
            a.xdist = pytest and has(a.python, "xdist")
        def cannot(message):
            raise CannotCheck(message)
        safe = Safety(root, a, cannot)
        if a.json:
            safe_report(a.json, safe)
        with safe.temp("flaky-") as tmp:
            lab = Lab(a, tmp, safe)
            code = generic(a, lab) if a.cmd is not None else suite(a, lab)
    except CannotCheck as e:
        print(f"could not check: {e}", file=sys.stderr)
        code = 2
    except KeyboardInterrupt:
        print("stopped before the end; nothing concluded", file=sys.stderr)
        code = 2
    except Exception as e:  # a crash here must not look like exit 1, "problem found"
        print(f"could not check: {type(e).__name__}: {e}", file=sys.stderr)
        code = 2
    sys.exit(code)


if __name__ == "__main__":
    main()
