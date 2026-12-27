#!/usr/bin/env python3
"""Check the claim "I fixed the bug". Standard library only.

prove    run the new tests on the old code (must fail, for a real reason) and on the
         new code (must pass), several times, then run the rest of the suite
bisect   find the commit that introduced the bug

Everything runs in temporary copies. Your files and git state are not changed."""
import ast
import difflib
import json
import shlex
import traceback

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

TESTLIKE = re.compile(r"(^|/)(tests?|__tests__|spec|testdata|fixtures|__snapshots__|__mocks__)/|(^|/)conftest\.py$|(^|/)test_[^/]*\.py$"
                      r"|_test\.(py|go)$|\.(test|spec)\.[cm]?[jt]sx?$")
TESTFILE = re.compile(r"(^|/)test_[^/]*\.py$|_test\.(py|go)$|\.(test|spec)\.[cm]?[jt]sx?$|(^|/)__tests__/[^/]+\.[cm]?[jt]sx?$")
JUNK = {".git", ".nobluff", "__pycache__", ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"}
# Output that means the check could not start, whatever its exit code was.
CANNOT_RUN = re.compile(r"^(?:E\s+)?(?:\w+\.)*(?:SyntaxError|IndentationError|ModuleNotFoundError|ImportError)\b.*|.*\bfixture '[^']+' not found.*"
                        r"|.*Cannot find (?:module|package).*|.*ERR_MODULE_NOT_FOUND.*|.*\[(?:build|setup) failed\].*|.*command not found.*"
                        r"|.*can't open file .*|.*error: cannot find symbol.*|.*error\[E\d+\].*", re.M)
START = time.monotonic()
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

COMMON = '''
import json, os, sys
OUT, ROOT = os.environ["FIXPROOF_OUT"], os.environ["FIXPROOF_ROOT"]
def write(d):
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(json.dumps(d) + "\\n")
def describe(kind, value, tb):
    frames = []
    while tb is not None:
        frames.append(os.path.realpath(tb.tb_frame.f_code.co_filename))
        tb = tb.tb_next
    return {"types": [c.__name__ for c in kind.__mro__], "msg": str(value)[:20000], "frames": frames}
def leaks():
    found, prefix = [], os.path.realpath(sys.prefix) + os.sep
    for m in list(sys.modules.values()):
        f = getattr(m, "__file__", None)
        if isinstance(f, str):
            f = os.path.realpath(f)
            if f.startswith(ROOT + os.sep) and not f.startswith(prefix) and "site-packages" not in f:
                found.append(f)
    if found:
        write({"leak": sorted(found)[:5]})
'''
PYTEST = COMMON + '''
import pytest
@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    rep = (yield).get_result()
    status = {"passed": "pass", "failed": "fail"}.get(rep.outcome, "skip")
    if rep.when != "call" and status == "pass":
        return
    d = {"id": item.nodeid, "file": os.path.realpath(str(item.fspath)), "status": status, "when": rep.when}
    if status == "fail" and call.excinfo is not None:
        d.update(describe(call.excinfo.type, call.excinfo.value, call.excinfo.tb))
    elif status == "fail":
        d["msg"] = str(rep.longrepr)[:2000]
    write(d)
@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_make_collect_report(collector):
    rep = (yield).get_result()
    if rep.outcome == "failed":
        write({"id": collector.nodeid or "collection", "file": os.path.realpath(str(collector.fspath)), "status": "fail",
               "when": "collect", "msg": str(rep.longrepr)[-2000:]})
def pytest_sessionfinish():
    leaks()
'''
UNITTEST = COMMON + '''
import unittest
def where(test):
    m = sys.modules.get(type(test).__module__)
    return os.path.realpath(getattr(m, "__file__", None) or "")
class Result(unittest.TextTestResult):
    def note(self, test, status, err=None):
        d = {"id": test.id(), "file": where(test), "status": status, "when": "call"}
        if err:
            d.update(describe(*err))
        if type(test).__name__ == "_FailedTest":
            d["when"], d["file"] = "collect", ""
        elif type(test).__name__ == "_ErrorHolder":
            d["when"], d["file"] = "setup", ""
        write(d)
    def addSuccess(self, test):
        super().addSuccess(test); self.note(test, "pass")
    def addFailure(self, test, err):
        super().addFailure(test, err); self.note(test, "fail", err)
    def addError(self, test, err):
        super().addError(test, err); self.note(test, "fail", err)
    def addSkip(self, test, reason):
        super().addSkip(test, reason); self.note(test, "skip")
    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err); self.note(test, "skip")
    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test); self.note(test, "fail")
    def addSubTest(self, test, sub, err):
        super().addSubTest(test, sub, err)
        if err is not None:
            self.note(test, "fail", err)
class Runner(unittest.TextTestRunner):
    resultclass = Result
    def run(self, test):
        try:
            return super().run(test)
        finally:
            leaks()
if __name__ == "__main__":
    try:
        unittest.main(module=None, testRunner=Runner)
    except Exception as e:  # unittest lets a syntax error in a test file through
        write(dict(describe(type(e), e, e.__traceback__), id="loading tests", file="", status="fail", when="collect",
                   msg=type(e).__name__ + ": " + str(e)))
        raise
'''


def fail(m):
    print(f"error: {m}", file=sys.stderr)
    sys.exit(2)


def phase(m):
    """A line of progress, with the time so far. Results already printed come out first."""
    s = int(time.monotonic() - START)
    sys.stdout.flush()
    print(f"[{s // 60}m{s % 60:02d}s] {m}", file=sys.stderr, flush=True)


def git(*a, cwd=None, env=None):
    r = subprocess.run(["git", *a], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return r.returncode, r.stdout.decode("utf-8", "surrogateescape"), r.stderr.decode("utf-8", "replace").strip()


def fold(s, keep=60):
    """Replace long {...} and [...] values, so a cut never lands inside one."""
    out, i = "", 0
    while i < len(s):
        if s[i] in "{[":
            depth, quote, j = 0, "", i
            while j < len(s):
                c = s[j]
                if quote:
                    if c == "\\":
                        j += 1
                    elif c == quote:
                        quote = ""
                elif c == '"' or c == "'" and not s[j - 1].isalnum():
                    quote = c
                elif c in "{[":
                    depth += 1
                elif c in "}]":
                    depth -= 1
                    if not depth:
                        break
                j += 1
            if j >= len(s) or j - i > keep:
                out += s[i] + "..." + ("}" if s[i] == "{" else "]")
            else:
                out += s[i:j + 1]
            i = j + 1
        else:
            out += s[i]
            i += 1
    return out


def one_line(s, n=170):
    s = " ".join(re.sub(r" at 0x[0-9a-fA-F]+", "", ANSI.sub("", s or "")).split())
    if len(s) <= n:
        return s
    s = fold(s)
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + " ..."


def gist(msg):
    """The shortest part of a failure message that still says what was wrong."""
    lines = [x.strip() for x in msg.splitlines() if x.strip()]
    if not lines:
        return ""
    want = [x for x in lines if re.match(r"(Expected|Received)\b.*?: ", x)]
    if want:
        return one_line(", ".join(want[:2]))
    at = next((i for i, x in enumerate(lines) if x.startswith("assert ")), None)
    head = lines[at or 0]
    extra = ""
    if at is not None and not re.search(r" (==|!=|<=|>=|<|>|in|is) ", head):  # "assert False" needs its "where" line
        extra = next((x.lstrip("+ ") for x in lines[at + 1:] if x.startswith("+")), "")
    elif len(head) > 100 or "..." in head:
        i = next((i for i, x in enumerate(lines) if re.match(r"At index |First differing element|(Left|Right) contains|Differing items", x)), None)
        if i is not None:
            extra = " / ".join(lines[i:i + (1 if lines[i].startswith("At index") else 3)])
    note = re.sub(r"^AssertionError:?\s*", "", " ".join(lines[:at])) if at else ""
    return one_line(head) + (f", {one_line(extra)}" if extra else "") + (f"  ({one_line(note, 80)})" if note else "")


# ---------------------------------------------------------------- safe copies

def entries(safe, files, rel):
    """The part of a survey at rel, with the folders that lead to it."""
    got = [e for e in files if safe.under(e[1], rel) or e[0] == "dir" and safe.under(rel, e[1])]
    if not any(safe.under(e[1], rel) for e in got):
        fail(f"{rel} is empty, missing or never copied (.env files and .nobluff are left out)")
    return got


def add(safe, copy, files):
    """Put files of the working version into a copy that exists, over what is there."""
    todo = []
    for kind, rel, size in files:
        if kind != "deps":
            if kind == "dir" and (copy / rel).is_dir() and not (copy / rel).is_symlink():
                continue
            p = safe.target(copy, rel)
            if p.is_dir():
                shutil.rmtree(p)
            elif p.is_file():
                p.unlink()
            (p if kind == "dir" else p.parent).mkdir(parents=True, exist_ok=True)
        if kind != "dir":
            todo.append((kind, rel, size))
    safe.copy(copy, todo)


class Project:
    """The user's repo, and how to make throwaway copies of it."""

    def __init__(self, a):
        code, top, err = git("rev-parse", "--show-toplevel")
        if code:
            fail("run this inside a git repository")
        self.root = Path(os.path.realpath(top.rstrip("\n")))
        self.sub = Path(os.path.realpath(".")).relative_to(self.root)
        self.count = 0
        self.outside = {}  # path in the copies -> file outside the repo
        self.safe = Safety(self.root, a, fail)
        self.files = {"working": self.safe.survey()}
        self.linked = [Path(rel) for kind, rel, _ in self.files["working"] if kind == "deps"]
        if a.action == "prove":
            self.safe.check_size([(self.listing(a.old), 3), (self.listing(a.new), 2)])
        else:
            self.safe.check_size([(self.listing(a.bad), 1)])

    def listing(self, ref):
        """What a copy of this version holds."""
        if ref != "working":
            ref = self.sha(ref)
        if ref not in self.files:
            self.files[ref] = self.safe.git_files(ref)
        return self.files[ref]

    def sha(self, ref):
        code, out, _ = git("rev-parse", "--verify", "--quiet", ref + "^{commit}")
        if code:
            fail(f"unknown git ref {ref}")
        return out.strip()

    def rel(self, name):
        p = Path(os.path.realpath(name))
        try:
            return p.relative_to(self.root).as_posix()
        except ValueError:
            fail(f"{name} is outside the repository")

    def place(self, spec):
        """Turn FILE or SRC:DEST into a path in the repo, remembering files that live elsewhere."""
        src, sep, dest = (spec, "", "") if os.path.exists(spec) else spec.rpartition(":")
        if not sep:
            real = Path(os.path.realpath(spec))
            if self.root in real.parents:
                return self.rel(spec)
            if not real.is_file():
                fail(f"no such file: {spec}")
            if real.suffix == ".go":
                fail(f"say which package {spec} belongs to, e.g. --tests {spec}:pkg/shop/{real.name}")
            near = [os.path.dirname(f) for f in git("ls-files", "-z", cwd=self.root)[1].split("\0")
                    if TESTFILE.search(f) and f.endswith(real.suffix) and (self.root / self.sub) in (self.root / f).parents]
            rel = Path(max(sorted(set(near)), key=near.count) if near else self.sub, real.name).as_posix()
            if (self.root / rel).exists():
                fail(f"{rel} already exists; name a place with --tests {spec}:DEST")
            src = spec
        else:
            if not os.path.exists(src):
                fail(f"no such file: {src}")
            rel = self.rel(os.path.join(dest, os.path.basename(src)) if dest.endswith("/") or os.path.isdir(dest) else dest)
        self.outside[rel] = Path(os.path.realpath(src))
        print(f"using {src} as {rel} in the copies")
        return rel

    def kept_out(self, msg):
        """Why a failure may be ours: it says that a file is missing, and the copies left that file out."""
        if not re.search(r"(?i)no such file|not found|could not find|cannot find|does not exist|doesn't exist|invalid path|ENOENT|FileNotFound", msg):
            return ""
        gone = [(x, start) for start, x in self.safe.said if start.startswith("Left out")] + [(x, "--leave-out") for x in self.safe.leave]
        for x, start in sorted(gone, key=lambda g: -len(g[0])):
            full = re.search(rf"(?<![\w.-]){re.escape(x)}(?![\w.-])", msg)
            if full or re.search(rf"[/\\'\"\s]{re.escape(os.path.basename(x))}(?![\w.-])", msg):
                return f"needs {x}, which this script left out of the copies" + (
                    f" as a possible secret. To copy it: --keep-file {shlex.quote(x)}" if "secrets" in start else " because of --leave-out" if start == "--leave-out"
                    else " as a link that leads outside the project" if "links" in start else "")
        return ""

    def source(self, rel):
        return self.outside.get(rel, self.root / rel)

    def fresh(self, label):
        self.count += 1
        return self.work / f"{label}{self.count}"

    def at(self, ref, label):
        dst = self.fresh(label)
        if ref == "working":
            self.safe.copy(dst, self.files[ref])
        else:
            self.safe.git_copy(ref, dst, self.listing(ref))
        return dst

    def put(self, rel, tree, source=None):
        """Put a file or folder into a copy: from another copy, from outside the repo, or from the working files."""
        if source is None and rel not in self.outside:
            files = self.files["working"]
            if ".nobluff" in Path(rel).parts:  # never part of a copy, but a script kept there may be named
                files = [("file", rel, 0)] if (self.root / rel).is_file() else []
            return add(self.safe, tree, entries(self.safe, files, rel))
        src, dst = (source / rel if source else self.outside[rel]), self.safe.target(tree, rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir():
            shutil.rmtree(dst)
        elif dst.exists():
            dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)

    def again(self, tree):
        dst = self.fresh("run")
        shutil.copytree(tree, dst, symlinks=True)
        return dst


RUNNERS = (("pytest", r"\bpy\.?test\b"), ("unittest", r"-m\s+unittest\b"), ("vitest", r"\bvitest\b|\b(?:vp|vite-plus)\s+(?:run\s+)?test\b"), ("jest", r"\bjest\b"),
           ("go", r"\bgo\s+test\b"))
# What each runner prints about its results, to recognise one behind a wrapper.
SIGNS = (("vitest", r"^\s*Test Files  +.*\d+ (?:passed|failed)|^\s*RUN +v\d+\.\d+"), ("jest", r"^Test Suites: .*\d+ total"), ("pytest", r"^=+ .*\d+ (?:passed|failed|error).* in [\d.]+s"),
         ("unittest", r"^Ran [1-9]\d* tests? in [\d.]+s$"), ("go", r"^--- (?:PASS|FAIL): Test|^ok  \t"))


def spelled_out(cmd, folder=".", seen=()):
    """The command with the package.json scripts it calls written out, and theirs."""
    try:
        scripts = json.loads(Path(folder, "package.json").read_text("utf-8")).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return cmd
    out = cmd
    for m in re.finditer(r"\b(?:npm|yarn|pnpm|bun)\s+(?:(?:-s|--silent)\s+)?(?:run(?:-script)?\s+)?([\w:.-]+)", cmd):
        name = "test" if m.group(1) == "t" else m.group(1)
        if isinstance(scripts.get(name), str) and name not in seen and not re.match(r"bun\s+test\b", m.group(0)):
            out += "\n" + spelled_out(scripts[name], folder, (*seen, name))
    return out


def detect(cmd):
    full = spelled_out(cmd)
    return next((kind for text in (cmd, full) for kind, rx in RUNNERS if re.search(rx, text)), "exit")


def looks_like(out):
    """The runner whose results these are, for a command that hides it."""
    return next((kind for kind, rx in SIGNS if re.search(rx, out, re.M)), None)


def tool_said(out):
    """The line of the output that says why the tool stopped, which is seldom among the last ones."""
    lines = [x.strip() for x in out.splitlines() if x.strip() and not re.match(r"\s*at |\s*Node\.js v|\s*\^+$", x)]
    rx = r"^(?:\w*Error|error|fatal|ERR!?|npm error|\S+: error)\b ?[:\[]?.*\w|\b(?:unknown option|Expected a single value|command not found|No test files found|not found)\b"
    line = next((x for x in lines if re.search(rx, x)), None)
    return f"The tool said: {one_line(line, 300)}\n" if line else ""


def ran_nothing(out):
    """A test command that says it ran no tests, whatever its exit code was."""
    return bool(re.search(r"\bno tests (?:ran|found|were (?:run|found|executed))|\bRan 0 tests\b|\bcollected 0 items\b|\[no test files\]|\b0 passing\b|\bno tests to run\b", out, re.I)
                and not re.search(r"\b[1-9]\d* (?:passed|failed|passing|failing)\b|\bRan [1-9]\d* tests?\b|^ok\s+\S+\s+(?!.*no tests to run)|^--- (?:PASS|FAIL)", out, re.M))


class Tests:
    """Runs a test command in a copy and says what happened to each test."""

    def __init__(self, project, cmd, kind, files, timeout, expect, paths):
        self.p, self.cmd, self.files, self.timeout, self.paths = project, cmd, files, timeout, paths
        self.kind = detect(cmd) if kind == "auto" else kind
        try:
            self.expect = re.compile(expect) if expect else None
        except re.error as e:
            fail(f"--expect is not a valid regex: {e}")
        self.plugins = project.work / "plugins"
        self.plugins.mkdir()
        (self.plugins / "_fixproof_pytest.py").write_text(PYTEST)
        (self.plugins / "_fixproof_unittest.py").write_text(UNITTEST)

    def command(self, focused):
        cmd = self.cmd
        names = [os.path.relpath(f, self.p.sub.as_posix()) for f in self.files]
        slot = "{tests}" in cmd
        if self.kind == "go":
            names = sorted({"./" + (os.path.dirname(n) or ".") for n in names})
            cmd = re.sub(r"\s\./\.\.\.", "", cmd)
            cmd = re.sub(r"\bgo\s+test\b", "go test -json -count=1", cmd, count=1)
            names = names if focused else ["./..."]
        elif not focused:
            for n in names:
                cmd = re.sub(rf"(?<=\s)['\"]?{re.escape(n)}['\"]?(?=\s|$)", "", cmd)
            names = []
        elif self.kind == "unittest":
            cmd = re.sub(r"\sdiscover\b.*", "", cmd)
        if self.kind == "unittest":
            cmd = re.sub(r"-m\s+unittest\b", "-m _fixproof_unittest", cmd)
        joined = " ".join(shlex.quote(n) for n in names)
        if slot:
            cmd = cmd.replace("{tests}", joined)
        elif self.kind != "exit" and not (self.kind == "pytest" and detect(cmd) != "pytest"):
            extra = [n for n in names if n not in shlex.split(cmd, posix=True)]
            if self.kind in ("jest", "vitest") and re.match(r"\s*npm\b", cmd) and " -- " not in cmd:
                cmd += " --"
            cmd = " ".join([cmd] + [shlex.quote(n) for n in extra])
        return cmd

    def run(self, tree, focused=True, seed=0):
        """Return {"tests": {id: record}, "out": text, "code": int or None on timeout, "leak": [...]}."""
        self.p.count += 1
        report = self.p.work / f"report{self.p.count}"
        cmd, cwd = self.command(focused), tree / self.p.sub
        if not cwd.is_dir():
            return {"tests": {}, "out": f"folder {self.p.sub} does not exist in this version", "code": 127, "leak": []}
        path = [self.plugins, cwd, cwd / "src", tree, tree / "src"] + [cwd / x for x in self.paths]
        if self.kind == "unittest" and focused:
            path += [(tree / f).parent for f in self.files]
        env = {k: v for k, v in self.p.safe.env(tree, cwd).items() if not k.startswith("GIT_") and k != "PYTEST_CURRENT_TEST"}
        path += [x for x in env["PYTHONPATH"].split(os.pathsep) if x not in map(str, path)]
        env.update(PYTHONPATH=os.pathsep.join(map(str, path)), PYTHONHASHSEED=str(seed), PYTHONDONTWRITEBYTECODE="1", FIXPROOF_OUT=str(report),
                   FIXPROOF_ROOT=str(self.p.root))
        if self.kind == "pytest":
            env["PYTEST_ADDOPTS"] = (env.get("PYTEST_ADDOPTS", "") + " --maxfail=0 -p _fixproof_pytest").strip()
        elif self.kind in ("jest", "vitest"):
            flags, full = {"jest": ("--ci", "--json"), "vitest": ("--reporter=json",)}[self.kind], spelled_out(cmd, cwd)
            cmd = re.sub(r"\s--outputFile[=\s]\S+", "", cmd)
            cmd += "".join(f" {x}" for x in flags if not re.search(rf"(?<!\S){x}(?!\S)", full)) + f" --outputFile={shlex.quote(str(report))}"
            if self.kind == "vitest":
                env["CI"] = "1"  # enough to stop it from watching; a second --run is an error
                if re.search(r"(?<!\S)(?:--watch|-w)(?!\S)", full) and not re.search(r"(?<!\S)--run\b", full):
                    cmd += " --run"
        code, out, _ = self.p.safe.run(self.p.safe.rewrite(cmd, tree), cwd, env, self.timeout)
        out = ANSI.sub("", out)
        text = report.read_text("utf-8", "replace") if report.is_file() else ""
        names = self.p.safe.missing(out, text)
        if names:
            fail(f"the test output names {', '.join(names)}, which was left out, so it proves nothing. Pass a test value: --env {names[0]}=test\n{tail(out)}")
        leak, records = [], []
        if self.kind in ("pytest", "unittest"):
            for line in text.splitlines():
                try:
                    d = json.loads(line)
                except ValueError:  # cut short by a kill
                    continue
                leak += d["leak"] if "leak" in d else []
                records += [d] if "id" in d else []
        elif self.kind in ("jest", "vitest"):
            records = self.read_js(text)
        elif self.kind == "go":
            records = self.read_go(out, focused, tree)
        elif code is not None:
            m = None if re.search(r"\b[1-9]\d* (?:passed|passing)\b", out) else CANNOT_RUN.search(out)  # tests ran, so that text is about something else
            empty = "the command ran no tests" if ran_nothing(out) else ""
            records = [{"id": "command", "file": "", "status": "pass" if code == 0 and not empty else "fail", "when": "exit", "msg": out[-4000:],
                        "broken": empty or m.group(0) if m or empty else f"exit code {code}" if code in (125, 126, 127) or code < 0 or code > 128 else ""}]
        tests, mine = {}, {os.path.realpath(tree / f) for f in self.files}
        rank = {"assert": 0, "crash": 1, "unclear": 2, "broken": 3}
        for r in records:
            r["id"] = r["id"].replace(str(tree), "<copy>")  # a parameter can hold the folder, which differs in every run
            if focused and r["file"] and mine and r["file"] not in mine and r["when"] != "collect":
                continue
            if r["status"] == "fail":
                r["why"], r["say"] = self.classify(r, tree)
            old = tests.get(r["id"])
            worse = old is None or (r["status"] == "fail" and (old["status"] != "fail" or rank[r["why"]] < rank[old["why"]]))
            if worse or (old["status"] == "pass" and r["status"] == "skip"):
                tests[r["id"]] = r
        return {"tests": tests, "out": out, "code": code, "leak": leak}

    def read_js(self, text):
        try:
            files = json.loads(text)["testResults"]
        except (ValueError, KeyError, TypeError):
            return []
        res = []
        for f in files:
            path = os.path.realpath(f.get("name", ""))
            cases = f.get("assertionResults") or []
            if f.get("status") == "failed" and not any(c.get("status") == "failed" for c in cases):
                res.append({"id": os.path.basename(path), "file": path, "status": "fail", "when": "collect", "msg": f.get("message", "")})
            for c in cases:
                msg = ANSI.sub("", "\n".join(c.get("failureMessages") or []))
                m = re.match(r"\s*(?:Error: )?(\w*Error)\b", msg)
                types = ["AssertionError"] if re.search(r"\bexpect\w*\(|AssertionError|ERR_ASSERTION|\bSnapshot `|^Error: expected ", msg) else [m.group(1) if m else "Error"]
                res.append({"id": f"{os.path.basename(path)} > {c.get('fullName') or c.get('title')}", "file": path, "title": c.get("title"), "when": "call", "types": types, "msg": re.split(r"\n\s+at ", msg)[0],
                            "status": {"passed": "pass", "failed": "fail"}.get(c.get("status"), "skip"),
                            "frames": [os.path.realpath(x) for x in re.findall(r"^\s+at .*?(/[^\s():]+):\d+", msg, re.M)]})
        return res

    def read_go(self, out, focused, tree):
        wanted = set()
        for f in self.files if focused else []:
            if (tree / f).is_file():
                wanted |= set(re.findall(r"^func\s+(Test\w+|Example\w*|Fuzz\w+)", (tree / f).read_text("utf-8", "replace"), re.M))
        text, status, plain = {}, {}, []
        for line in out.splitlines():
            try:
                e = json.loads(line)
                key = (e.get("Package") or e.get("ImportPath") or "", e.get("Test") or "")
            except (ValueError, AttributeError):
                plain.append(line)
                continue
            if e.get("Action") in ("output", "build-output"):
                text[key] = text.get(key, "") + e.get("Output", "")
            elif e.get("Action") in ("pass", "fail", "skip"):
                status[key] = e["Action"]
        res = []
        ran_fail = {p for (p, t), s in status.items() if t and s == "fail"}
        for (pkg, test), s in status.items():
            if not test:
                if s == "fail" and pkg not in ran_fail:
                    why = "\n".join(plain + [v for (p, t), v in text.items() if not t and p.split(" ")[0] == pkg])
                    res.append({"id": pkg, "file": "", "status": "fail", "when": "collect", "msg": why})
                continue
            if wanted and test.split("/")[0] not in wanted:
                continue
            if s == "fail" and any(p == pkg and t.startswith(test + "/") and x == "fail" for (p, t), x in status.items()):
                continue  # the failing subtest says more than its parent
            msg = "\n".join(x for x in text.get((pkg, test), "").splitlines() if not re.match(r"\s*(=== |--- )", x))
            panic = "panic: " in msg
            res.append({"id": f"{pkg}.{test}", "file": "", "status": s, "when": "call", "msg": msg[msg.find("panic: "):] if panic else msg,
                        "types": ["panic" if panic else "AssertionError"],
                        "frames": [os.path.realpath(x) for x in re.findall(r"^\s+(/[^\s:]+\.go):\d+", msg, re.M)] if panic else []})
        return res

    def classify(self, r, tree):
        """Why did this test fail? assert and crash can show a bug; unclear and broken cannot."""
        msg, types, when = r.get("msg", "").replace(str(tree) + os.sep, ""), r.get("types") or [], r["when"]
        if when == "exit":
            if r["broken"]:
                return "broken", "the command could not run: " + one_line(r["broken"])
            last = next((x for x in reversed(msg.splitlines()) if x.strip()), "no output")
            if self.expect:
                m = self.expect.search(msg)
                return ("assert", "output matches --expect: " + one_line(m.group(0))) if m else ("unclear", "output does not match --expect: " + one_line(last))
            return "unclear", "an exit code cannot say why it failed. Last line: " + one_line(last)
        if when == "collect":
            lines = [x.strip() for x in msg.splitlines() if x.strip()]
            key = [x for x in lines if re.search(r"\w*(Error|Exception)\b|undefined|Cannot find|not declared|unknown field", x)]
            return "broken", "the test file did not load: " + one_line(re.sub(r"^E\s+", "", key[-1] if key else (lines or ["unknown reason"])[-1]))
        name = types[0] if types else ""
        kept_out = self.p.kept_out(r.get("msg", ""))
        if kept_out:
            return "broken", kept_out
        short = gist(msg)
        said = short if not name or short.startswith(name) or name in ("AssertionError", "Failed", "Error") else f"{name}: {short}"
        if "FixtureLookupError" in types:
            return "broken", "missing fixture: " + one_line(msg)
        root = str(tree) + os.sep
        ours = [f[len(root):] for f in r.get("frames", []) if f.startswith(root) and "node_modules/" not in f and "site-packages/" not in f]
        code = [f for f in ours if f not in self.files and not TESTLIKE.search(f)]
        if "SyntaxError" in types or ("ImportError" in types and not code):
            return "broken", said
        if {"FileNotFoundError", "ENOENT"} & set(types) or "ENOENT" in msg:
            lost = [f for f in getattr(self, "added", []) if os.path.basename(f) in msg and not (tree / f).exists()]
            if lost:
                return "broken", f"needs {lost[0]}, which the old code does not have (add it with --also)"
        proof = {"AssertionError", "Failed", "DocTestFailure"} & set(types) and when == "call"
        if self.expect:
            if self.expect.search(f"{name}: {msg}"):
                return "assert" if proof else "crash", said
            return "unclear", "does not match --expect: " + said
        if proof:
            return "assert", said
        if when != "call":
            return "unclear", f"failed in {when}, not in the test: {said}"
        if code and "ImportError" not in types:
            return "crash", f"{said}  (raised under {code[-1]})"
        return "unclear", "the test stopped before checking a result: " + said


def leak_check(run):
    if run["leak"]:
        fail("tests imported your live code instead of the temporary copy, so the result would mean nothing: " + run["leak"][0]
             + "\npass the folder that holds the package, e.g. --path packages/shop/src")


def tail(out, n=8):
    return "\n".join("   | " + x[:200] for x in [y for y in out.splitlines() if y.strip()][-n:])


def changed_files(p, old, new):
    code, out, err = git("diff", "--name-only", "-z", "--no-renames", old, *([] if new == "working" else [new]), cwd=p.root)
    if code:
        fail(err)
    names = [n for n in out.split("\0") if n]
    if new == "working":
        names += [n for n in git("ls-files", "-o", "--exclude-standard", "-z", cwd=p.root)[1].split("\0") if n]
    return sorted({n for n in names if not n.startswith(".nobluff/")})


def pieces(name, text):
    """Split a test file into named tests and top-level values: {name: [(what to compare, source lines)]}."""
    res, lines = {}, text.splitlines()
    if name.endswith(".py"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return {}

        def visit(body, prefix):
            for n in body:
                if isinstance(n, ast.ClassDef):
                    visit(n.body, prefix + n.name + ".")
                    continue
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key, start = n.name, min([n.lineno] + [d.lineno for d in n.decorator_list])
                elif isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name):
                    key, start = n.targets[0].id, n.lineno
                else:
                    continue
                res.setdefault(prefix + key, []).append((ast.dump(n), lines[start - 1:n.end_lineno]))
        visit(tree.body, "")
        return res
    rx = r"^func\s+(Test\w+)" if name.endswith(".go") else r"^\s*(?:it|test)(?:\.\w+(?:\([^()]*\))?)*\(\s*(['\"`].+?['\"`])\s*,"
    for m in re.finditer(rx, text, re.M):
        start = text.count("\n", 0, m.start(1))
        while start and not re.match(r"\s*(?:it|test|func)\b", lines[start]):
            start -= 1
        deep, end = indent(lines[start]), start + 1
        while end < len(lines) and (not lines[end].strip() or indent(lines[end]) > deep):
            end += 1
        if end < len(lines) and indent(lines[end]) == deep and re.match(r"\s*[)}\]]", lines[end]):
            end += 1
        block = lines[start:end]
        res.setdefault(m.group(1), []).append(("".join("".join(block).split()), block))
    return res


def indent(line):
    return len(line) - len(line.lstrip())


def only_added(a, b):
    """Every line of a is still in b, in the same order."""
    rest = iter(b)
    return all(x in rest for x in a)


def edited(base, newest, files):
    """Existing tests whose own lines were changed, as [(where, old lines, new lines)]. Pure additions are left out."""
    res = []
    for f in files:
        if not (base / f).is_file() or not (newest / f).is_file():
            continue
        texts = [(d / f).read_text("utf-8", "replace") for d in (base, newest)]
        if only_added(*(x.splitlines() for x in texts)):
            continue
        old, new = (pieces(f, x) for x in texts)
        for k in old:  # a name can be used twice, so match equal ones first
            left, now = list(old[k]), list(new.get(k, []))
            for x in old[k]:
                same = next((y for y in now if y[0] == x[0]), None)
                if same:
                    left.remove(x)
                    now.remove(same)
            for x in left if now else []:
                a = [z.strip() for z in x[1] if re.search(r"\w", z)]
                options = [[z.strip() for z in y[1] if re.search(r"\w", z)] for y in now]
                if any(only_added(a, b) for b in options):
                    continue
                b = max(options, key=lambda b: difflib.SequenceMatcher(None, a, b, autojunk=False).ratio())
                hunks = [(a[i:j], b[m:n]) for op, i, j, m, n in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes() if op in ("replace", "delete")]
                if hunks:
                    res.append((f"{f}: {k}", [z for h in hunks for z in h[0]], [z for h in hunks for z in h[1]]))
    return res


def before(old, i, say):
    """How a test that fails on the new code behaved on the old code."""
    if old["code"] is None:
        return "timed out"
    r = old["tests"].get(i)
    if r is None:
        load = [x for x in old["tests"].values() if x.get("when") == "collect"]
        return load[0]["say"] if load else "did not run"
    if r["status"] != "fail":
        return "passed, so the change broke this" if r["status"] == "pass" else "skipped"
    return "the same failure" if r["say"] == say else "a different failure: " + r["say"]


def title(kind, i, record):
    """The name of a test as its file spells it."""
    if kind == "pytest":
        return i.split("[")[0].rsplit("::")[-1]
    if kind == "unittest":
        return i.split(" ")[0].rsplit(".")[-1]
    if kind == "go":
        return re.sub(r"/.*", "", i.rsplit(".Test")[-1] if ".Test" not in i else "Test" + i.split(".Test", 1)[1])
    return (record or {}).get("title") or i


def prove(a, p):
    old, new = p.sha(a.old), a.new if a.new == "working" else p.sha(a.new)
    changed = changed_files(p, old, new)
    phase("copying both versions")
    newest = p.at(new, "new")
    there = lambda f: (newest / f).exists()
    tests = [p.place(t) for t in a.tests] or [f for f in changed if TESTFILE.search(f) and there(f)]
    also = [p.place(t) for t in a.also]
    for f in tests + also:
        if f in p.outside or new == "working" and not there(f) and (p.root / f).exists():  # e.g. a script kept in .nobluff
            p.put(f, newest)
    if not tests:
        fail("no changed test files found; name them with --tests" if not a.tests else "no test files given")
    for f in tests + also:
        if not there(f):
            fail(f"no such file in the new version: {f}")
    if any((newest / f).is_dir() for f in tests):
        fail("--tests takes files, not folders")
    support = [f for f in changed if TESTLIKE.search(f) and f not in tests + also and there(f) and not TESTFILE.search(f)]
    source = [f for f in changed if f not in tests + also + support and not TESTLIKE.search(f)]
    fixed = [f for f in also if f in changed and not TESTLIKE.search(f)]
    if fixed and not source:
        fail(f"--also puts the fix itself ({', '.join(fixed)}) on the old code, so nothing is left to compare. Use it only for test helpers and data")
    if fixed:
        print(f"WARNING: --also puts {', '.join(fixed)} on the old code. If that is part of the fix, this result means nothing")
    if not source:
        fail(f"no code changed since {a.old}, only tests; --old must be a commit from before the fix")
    t = Tests(p, a.cmd, a.kind, tests, a.timeout, a.expect, a.path)
    t.added = changed
    base = p.at(old, "old")
    edits = edited(base, newest, [f for f in tests if f not in p.outside])
    beside = edited(base, newest, [f for f in changed if TESTFILE.search(f) and f not in tests])
    reads = lambda tree: "\n".join((tree / f).read_text("utf-8", "replace") for f in dict.fromkeys(tests + changed) if TESTFILE.search(f) or f in tests if (tree / f).is_file())
    had, has = reads(base), reads(newest)
    plain_old = p.again(base)
    for f in tests + also + support:
        p.put(f, base, newest)
    print(f"old code: {a.old} ({old[:9]})   new code: {a.new}   reading results as: {t.kind}")
    print("test files put on both: " + ", ".join(tests + also))
    if support:
        text = "\n".join((newest / f).read_text("utf-8", "replace") for f in tests)
        used = [f for f in support if os.path.basename(f) == "conftest.py" or not f.endswith("__init__.py")
                and re.search(rf"\b{re.escape(os.path.basename(f) if not f.endswith('.py') else Path(f).stem)}\b", text)]
        rest = len(support) - len(used[:8])
        print("  with their helpers and data: " + ", ".join(used[:8] + ([f"{rest} other changed file{'s' * (rest > 1)} from test folders"] if rest else [])))
    if edits:
        print("\nWARNING: tests that already existed were edited. Check that the new input or expected value is right, not just what the new code returns:")
        for where, a_, b_ in edits[:5]:
            print(f"  {where}")
            for mark, side in (("old", a_), ("new", b_)):
                print("\n".join(f"      {mark}: {one_line(x)}" for x in side[:4] or ["(removed)"]) + (f"\n      ... {len(side) - 4} more lines" if len(side) > 4 else ""))
        if len(edits) > 5:
            print(f"  ... and {len(edits) - 5} more")
    scope = "\nShown for the cases in these tests only." + (" Existing tests were edited; see the warning above." if edits else "")

    def runs(tree, label):
        res = []
        for i in range(a.repeat):
            phase(f"new tests on the {label} code, run {i + 1} of {a.repeat}")
            copy = p.again(tree)
            r = t.run(copy, seed=i)
            shutil.rmtree(copy, ignore_errors=True)
            leak_check(r)
            if r["code"] is None:
                fail(f"the tests took over {a.timeout}s on the {label} code. If the bug is a hang, put a short time limit inside the test so it fails cleanly; "
                     "otherwise raise --timeout")
            if not r["tests"]:
                fail(f"no test results on the {label} code (exit {r['code']})\n{tool_said(r['out'])}{tail(r['out'])}")
            hidden = looks_like(r["out"]) if t.kind == "exit" and not a.expect and a.kind == "auto" else None
            if hidden:
                fail(f"these are {hidden} results, but the command hides that, so only its exit code was read. Run again with --kind {hidden}")
            res.append(r)
        return res

    news = runs(newest, "new")
    ids = list(dict.fromkeys(i for r in news for i in r["tests"]))
    status = lambda rs, i: [r["tests"].get(i, {}).get("status", "absent") for r in rs]
    first = lambda rs, i: next(r["tests"][i] for r in rs if r["tests"].get(i, {}).get("status") == "fail")
    bad = [i for i in ids if "fail" in status(news, i)]
    if bad:
        phase("some fail, so the new tests on the old code, to compare")
        was = t.run(p.again(base))
        leak_check(was)
        print("\nFails on the NEW code:")
        then = {}
        for i in bad:
            say = first(news, i)["say"]
            then[i] = before(was, i, say)
            print(f"  {i}  ({status(news, i).count('fail')} of {a.repeat} runs)\n      new: {say}\n      old: {then[i]}")
        if all(first(news, i)["why"] == "broken" for i in bad):
            ran = sum("pass" in status(news, i) for i in ids)
            print("\nCOULD NOT CHECK: " + (f"{len(bad)} of the tests do not run on the new code; the other {ran} pass there" if ran else
                                          f"the command failed on the new code too (exit {news[0]['code']}). If tests did run, name the runner with --kind" if t.kind == "exit" else
                                          "the tests do not run on the new code either"))
            return 2
        real = ("assert", "crash")
        moved = [i for i in bad if then[i].startswith("a different") and was["tests"][i]["why"] in real and first(news, i)["why"] in real]
        fixed_now = [i for i in ids if set(status(news, i)) == {"pass"} and was["tests"].get(i, {}).get("status") == "fail" and was["tests"][i]["why"] in real]
        both = [i for i in bad if was["tests"].get(i, {}).get("status") == "fail"]
        if fixed_now and both:
            print(f"\nPARTLY FIXED: {len(fixed_now)} test(s) went from failing to passing, {len(both)} still fail(s)")
            print("  Now passing:")
            for i in fixed_now:
                print(f"    {i}\n        old: {was['tests'][i]['say']}")
            print("  Failing on both versions:\n" + "\n".join(f"    {i}" for i in both))
            worse = [i for i in bad if i not in both]
            if worse:
                print("  Not failing on the old code:\n" + "\n".join(f"    {i}" for i in worse))
        elif all("pass" in status(news, i) for i in bad):
            print("\nNOT FIXED: the tests are unstable on the new code")
        elif all(then[i].startswith("passed") for i in bad):
            print("\nTHE CHANGE BROKE SOMETHING: tests that passed on the old code fail on the new code")
        elif moved and "the same failure" not in then.values():
            print("\nSTILL FAILS, BUT DIFFERENTLY: the change had an effect, but the result is not what the tests expect. Compare the old and new lines above")
        else:
            print("\nNOT FIXED: tests fail on the new code")
        return 1
    good = [i for i in ids if set(status(news, i)) == {"pass"}]
    if not good:
        print("\nCOULD NOT CHECK: every test was skipped on the new code")
        return 2

    olds = runs(base, "old")
    load = [r["tests"][i] for r in olds[:1] for i in r["tests"] if r["tests"][i].get("when") == "collect"]
    groups = {"proof": [], "mixed": [], "unclear": [], "passes": []}
    for i in good:
        s = status(olds, i)
        why = {r["tests"][i].get("why") for r in olds if i in r["tests"]} - {None}
        if set(s) == {"fail"} and why <= {"assert", "crash"}:
            groups["proof"].append(i)
        elif "fail" in s and "pass" in s:
            groups["mixed"].append(i)
        elif set(s) == {"pass"}:
            groups["passes"].append(i)
        else:
            groups["unclear"].append(i)
    if groups["proof"]:
        print(f"\nFails on the old code, passes on the new code, {a.repeat} of {a.repeat} runs each:")
        for i in groups["proof"]:
            r = first(olds, i)
            print(f"  {i}\n      old: {'crash, check it is the bug you were told about: ' if r['why'] == 'crash' else ''}{r['say']}")
    if groups["mixed"]:
        print("\nFails on the old code only sometimes, so a pass on the new code could be luck:")
        for i in groups["mixed"]:
            print(f"  {i}  (failed {status(olds, i).count('fail')} of {a.repeat})")
    if groups["unclear"]:
        print("\nDid not get far enough on the old code to show anything:")
        for i in groups["unclear"][:15]:
            print(f"  {i}\n      {first(olds, i)['say'] if 'fail' in status(olds, i) else load[0]['say'] if load else 'did not run on the old code'}")
        if len(groups["unclear"]) > 15:
            print(f"  ... and {len(groups['unclear']) - 15} more")
        if t.kind == "exit" and not a.expect:
            print("  Read the old output below. If it shows the bug, run again with --expect 'text that only the bug prints'.\n" + tail(olds[0]["out"]))
        else:
            print("  Write the test against something both versions have. Add missing test helpers or data with --also, never the file being fixed.")
            lost = [f for f in git("ls-files", "-oi", "--exclude-standard", "--directory", cwd=p.root)[1].splitlines()
                    if not (JUNK | {"node_modules"}) & set(f.strip("/").split("/")) and Path(f.strip("/")) not in p.linked and not f.endswith(".pyc")]
            if lost and new == "working":
                print("  Files git ignores are not in the old copy: " + ", ".join(lost[:5]))
    in_text = lambda i, text: re.search(rf"(?<!\w){re.escape(title(t.kind, i, news[0]['tests'].get(i)))}(?!\w)", text)
    fresh = [i for i in groups["passes"] if had and in_text(i, has) and not in_text(i, had)]
    new_ones = f" New here: {', '.join(fresh[:5])}." if fresh else ""
    count = len(groups["passes"])
    only_passes = count and not (groups["proof"] or groups["mixed"] or groups["unclear"])
    if count and not only_passes:
        print(f"\nNot about this bug: {count} other test{'s' * (count > 1)} in these files pass{'es' * (count == 1)} on both versions.{new_ones}")
    if only_passes:
        print(f"\nNOT PROVEN: {'the only test passes' if count == 1 else f'all {count} tests pass'} on the old code too, so nothing here catches the bug.{new_ones}")
        return 1
    if not groups["proof"]:
        if groups["mixed"]:
            print("\nNOT PROVEN: no test fails every time on the old code. Force the timing, order or random input that triggers the bug")
            return 1
        said = " ".join(r["tests"][i].get("say", "") for r in olds for i in r["tests"])
        if re.search(r"ImportError|cannot import name|No module named|has no attribute|is not a function|Cannot find module|undefined: ", said):
            print("\nCOULD NOT TELL: on the old code the tests stop at a name that does not exist there.\n"
                  "This does not tell you whether the bug is fixed. Test the steps from the bug report, using only names both versions have")
        else:
            print("\nCOULD NOT TELL: the tests did not reach the bug on the old code, so failing there is not proof")
        return 2
    n = len(groups["proof"])

    if a.no_suite or (t.kind == "exit" and not a.suite):
        print(f"\nFIX SHOWN by {n} test(s). The rest of the suite was NOT run" + ("" if a.no_suite else "; pass --suite 'command'") + "." + scope)
        return 0
    s = t
    if a.suite:
        kind = detect(a.suite)
        shutil.rmtree(t.plugins)
        s = Tests(p, a.suite, kind if a.kind == "auto" or kind != "exit" else a.kind, tests, a.timeout, None, a.path)
    code, note = suite(p, s, newest, plain_old, beside)
    print(f"\nFIX SHOWN by {n} test(s)" + (". ", ", BUT THE SUITE FAILS. ", ", BUT THE SUITE WAS NOT CHECKED. ")[code] + note + "." * (not note.endswith(".")) + scope)
    return code


def suite(p, t, newest, plain_old, beside):
    print("\nRest of the suite on the new code:")
    if beside:
        print("  existing tests that this change edits, so a pass may not mean what it did: " + ", ".join(x[0] for x in beside[:5]) + (f" and {len(beside) - 5} more" if len(beside) > 5 else ""))

    def go(tree, label, seed=0):
        phase(f"whole suite on the {label}")
        copy = p.again(tree)
        r = t.run(copy, focused=False, seed=seed)
        shutil.rmtree(copy, ignore_errors=True)
        return r

    r = go(newest, "new code")
    leak_check(r)
    if r["code"] is None:
        return 2, f"The suite took over {t.timeout}s"
    if not r["tests"]:
        print(tool_said(r["out"]) + tail(r["out"]))
        return 2, "The suite gave no test results"
    fails = [i for i, x in r["tests"].items() if x["status"] == "fail"]
    passed = sum(x["status"] == "pass" for x in r["tests"].values())
    if not fails:
        print("  command exited 0" if t.kind == "exit" else f"  {passed} passed, 0 failed")
        if t.kind != "exit" and r["code"]:
            if r["code"] < 0 or r["code"] > 128 or t.kind == "pytest" and r["code"] > 1:
                print(tail(r["out"]))
                return 2, f"The suite stopped early, with exit code {r['code']}"
            print(f"  note: every test passed but the command exited {r['code']} (a coverage limit or plugin?)")
        return (0, "The suite passes") if passed else (2, "Every suite test was skipped")
    before, second = go(plain_old, "old code, to see which failures are new"), go(newest, "new code again")
    if before["code"] is None or second["code"] is None:
        return 2, "The suite timed out while checking whether its failures are new"
    was = {i for i, x in before["tests"].items() if x["status"] == "fail"}
    still = {i for i, x in second["tests"].items() if x["status"] == "fail"}
    fresh = [i for i in fails if i in still and i not in was]
    ours = [i for i in fails if "this script left out" in r["tests"][i]["say"]]
    for i in fails:
        mark = "NOT CHECKED" if i in ours else "was failing before the fix" if i in was else ("does not load" if r["tests"][i]["why"] == "broken" else "NEW FAILURE") if i in still else "unstable, passed on a second run"
        print(f"  {mark}: {i}\n      {r['tests'][i]['say']}")
    if t.kind == "exit":
        print(tail(r["out"]))
        if was:
            return 2, "The suite command failed before the fix too, so it cannot show whether the fix broke anything"
    real = [i for i in fresh if r["tests"][i]["why"] != "broken"]
    if real:
        return 1, f"{len(real)} test(s) that did not fail before now fail"
    if ours:
        options = sorted({m for i in ours for m in re.findall(r"--keep-file .+", r["tests"][i]["say"])})
        return 2, f"{len(ours)} test(s) need a file that this script left out of the copies, so they were not checked" + (". Run again with " + " ".join(options) if options else "")
    unloaded = [i for i in fails if r["tests"][i]["why"] == "broken" or r["tests"][i].get("when") == "collect"]
    if unloaded:
        return 2, f"{len(unloaded)} part(s) of the suite do not load in the copy, so their tests never ran" + ("" if passed else ", and no other test ran either") + ". Check whether they load in your folder"
    if not passed:
        return 2, "No suite test passed"
    return 0, f"{passed} suite tests pass; none of the {len(fails)} failure(s) come from the fix"


def bisect(a, p):
    good, bad = p.sha(a.good), p.sha(a.bad)
    if good == bad:
        fail("--good and --bad are the same commit")
    tests = [p.place(f) for f in a.tests]
    files = tests + [p.place(f) for f in a.also]
    for f in files:
        if not p.source(f).exists():
            fail(f"no such file: {f}")
    t = Tests(p, a.cmd, a.kind, tests, a.timeout, a.expect, a.path)

    def check(sha):
        phase(f"checking {sha[:9]}")
        tree = p.at(sha, "commit")
        for f in files:
            p.put(f, tree)
        r = t.run(tree)
        shutil.rmtree(tree, ignore_errors=True)
        leak_check(r)
        if r["code"] is None:
            return "skip", f"over {a.timeout}s"
        fails = [x for x in r["tests"].values() if x["status"] == "fail"]
        real = [x for x in fails if x["why"] in ("assert", "crash")]
        if t.kind == "exit" and r["code"] == 1 and not a.expect and fails[0]["why"] == "unclear":
            return "bad", one_line(fails[0]["say"].split("Last line: ")[-1])
        if real:
            return "bad", real[0]["say"]
        if fails:
            return "skip", fails[0]["say"]
        if any(x["status"] == "pass" for x in r["tests"].values()):
            return "good", ""
        return "skip", "no test results: " + one_line(tail(r["out"], 1))

    def show(sha, state, why):
        subject = git("log", "-1", "--format=%h %ad %s", "--date=short", sha, cwd=p.root)[1].strip()
        print(f"  {state:4}  {subject[:90]}" + (f"\n          {why}" if why and why != "no output" and state != "good" else ""), flush=True)

    print(f"reading results as: {t.kind}", flush=True)
    for sha, want, name in ((bad, "bad", "--bad"), (good, "good", "--good")):
        state, why = check(sha)
        show(sha, state, why)
        if state != want:
            fail(f"the {name} commit is not {want} according to this check" + {
                "bad": "; the check does not catch the bug there, so searching would find nonsense",
                "good": "; the bug may be older, or the check may need code that did not exist yet"}[want])
    # A private repo that borrows the user's objects: bisect notes never reach their .git.
    repo = p.work / "bisect"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    common = lambda x: Path(p.root, git("rev-parse", "--git-path", x, cwd=p.root)[1].strip()).resolve()
    (repo / ".git/objects/info/alternates").write_text(f"{common('objects')}\n")
    if common("shallow").is_file():
        shutil.copy(common("shallow"), repo / ".git/shallow")
    git("update-ref", "--no-deref", "HEAD", bad, cwd=repo)
    code, out, err = git("bisect", "start", "--no-checkout", bad, good, cwd=repo)
    seen, state = {bad: "bad", good: "good"}, None
    first = re.compile(r"^([0-9a-f]{40,64}) is the first ['\"]?bad['\"]? commit", re.M)  # newer git puts quotes around bad
    while not code and not first.search(out):
        sha = git("rev-parse", "--verify", "BISECT_HEAD", cwd=repo)[1].strip()
        if not sha or (sha in seen and seen[sha] == state):
            break
        state, why = check(sha)
        seen[sha] = state
        show(sha, state, why)
        code, out, err = git("bisect", state, sha, cwd=repo)
    m = first.search(out)
    if not m:
        left = re.findall(r"^[0-9a-f]{40,64}$", out, re.M)
        if left:
            print("\nCOULD NOT NARROW IT TO ONE COMMIT. The check did not run on some, so it is one of these:")
            for x in left:
                show(x, seen.get(x, "?"), "")
            return 2
        fail("git bisect stopped: " + one_line(out + " " + err, 400))
    culprit = m.group(1)
    parents = git("rev-list", "--parents", "-n", "1", culprit, cwd=p.root)[1].split()[1:]
    again = {x: check(x)[0] for x in [culprit] + parents}
    if again[culprit] != "bad" or any(again[x] == "bad" for x in parents):
        print(f"\nCOULD NOT CONFIRM: {culprit[:9]} came out first, but a second run disagreed. The check is unstable; fix that, then search again")
        return 2
    print("\nFIRST BAD COMMIT" + ("" if all(again[x] == "good" for x in parents) else " (the check could not run on its parent, so look at that one too)"))
    print(git("show", "--stat", "--format=%H%n%an, %ad%n%n%w(0,2,2)%B", "--date=short", culprit, cwd=p.root)[1].rstrip())
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action", metavar="{prove,bisect}")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--cmd", required=True, help="test command, e.g. 'python -m pytest'. Test files are added at the end, or where you write {tests}")
    shared.add_argument("--also", nargs="+", default=[], action="extend", metavar="FILE", help="test helpers or data, put on the old code too; never the file being fixed. SRC:DEST works here as well")
    shared.add_argument("--kind", default="auto", choices=["auto", "pytest", "unittest", "jest", "vitest", "go", "exit"], help="how to read results (default: from the command)")
    shared.add_argument("--expect", metavar="REGEX", help="the failure text must match this to count as the bug")
    shared.add_argument("--path", action="append", default=[], metavar="DIR", help="extra folder for PYTHONPATH, for packages not at the root or in src/")
    shared.add_argument("--timeout", type=int, default=600, help="seconds for each run (default 600)")
    Safety.options(shared)
    fmt = argparse.RawDescriptionHelpFormatter
    q = sub.add_parser("prove", parents=[shared], formatter_class=fmt, help="show that tests fail on the old code and pass on the new",
                       epilog="exit: 0 the fix is shown, 1 it is not (or the suite broke), 2 could not check")
    q.add_argument("--old", required=True, metavar="REF", help="commit from before the fix, e.g. HEAD or main")
    q.add_argument("--new", default="working", metavar="REF", help="fixed code: a commit, or 'working' for your current files (default)")
    q.add_argument("--tests", nargs="+", default=[], action="extend", metavar="FILE", help="new or changed test files (default: changed test files found by name). "
                   "Files outside the repo are fine: a test folder is chosen, or give SRC:DEST")
    q.add_argument("--repeat", type=int, default=3, help="runs on each version (default 3)")
    q.add_argument("--suite", metavar="CMD", help="full suite command (default: --cmd without the test files)")
    q.add_argument("--no-suite", action="store_true", help="skip the full suite")
    q = sub.add_parser("bisect", parents=[shared], formatter_class=fmt, help="find the commit that introduced the bug",
                       epilog="With a plain command: exit 0 means the bug is absent, 1 means present, anything else means this commit can't be tested.\n"
                              "Import errors, syntax errors and failed builds are skipped even when they exit 1.\n\n"
                              "exit: 0 the commit was found, 2 it could not be found")
    q.add_argument("--good", required=True, metavar="REF", help="commit without the bug")
    q.add_argument("--bad", default="HEAD", metavar="REF", help="commit with the bug (default HEAD)")
    q.add_argument("--tests", nargs="+", default=[], action="extend", metavar="FILE", help="test files to put on every commit; may be outside the repo, or SRC:DEST")
    a = ap.parse_args()
    if not a.action:
        ap.print_help()
        sys.exit(2)
    if a.timeout < 1 or getattr(a, "repeat", 1) < 1:
        fail("--timeout and --repeat must be at least 1")
    if not shutil.which("git"):
        fail("git is not installed")
    try:
        p = Project(a)
        with p.safe.temp("fixproof-") as p.work:
            code = (prove if a.action == "prove" else bisect)(a, p)
    except (OSError, shutil.Error) as e:
        print(f"error: {e}", file=sys.stderr)
        code = 2
    except Exception:  # a crash here must not look like exit 1, "problem found"
        traceback.print_exc()
        code = 2
    sys.exit(code)


if __name__ == "__main__":
    main()
