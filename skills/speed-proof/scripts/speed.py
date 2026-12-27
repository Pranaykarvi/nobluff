#!/usr/bin/env python3
"""Check "it's faster now": time one workload on two versions of the code, taking turns, and
only call a difference real when it is bigger than the noise on this machine. Also checks that
both versions print the same result. Works on temporary copies. Standard library only.

Exit 0: the claim held. Exit 1: slower, no clear gain, wrong output, or the new version failed.
Exit 2: could not check (bad input, machine too noisy, unstable output)."""
import hashlib
import math
import random
from statistics import median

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

RUN = {".py": [sys.executable], ".js": ["node"], ".mjs": ["node"], ".ts": ["npx", "--no-install", "tsx"], ".sh": ["bash"], ".rb": ["ruby"]}
LOCKS = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock", "Pipfile.lock", "requirements.txt", "Gemfile.lock"}
JUNK = {".git", "__pycache__", ".nobluff"}
RESAMPLES = 4000
ENOUGH = 0.2  # seconds of work in the old version, beyond start-up
SETUP_LIMIT = 900
EARLY = 5  # pairs of runs before the first look at the noise


class Stop(Exception):
    """Could not check: exit 2."""


class NewBroke(Exception):
    """The new version failed where the old one worked: exit 1."""


def git(root, *args, **env):
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, env={**os.environ, **env})
    if r.returncode:
        raise Stop(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def listed(root, files):
    """The entries of a survey that git tracks, or that are new and not ignored."""
    names = set(filter(None, os.fsdecode(git(root, "ls-files", "-coz", "--exclude-standard")).split("\0")))
    folders = {str(p) for n in names for p in Path(n).parents}
    ours = lambda rel: rel in names or any(str(p) in names for p in Path(rel).parents)  # a submodule is one name for a whole folder
    return [e for e in files if e[0] == "deps" or ours(e[1]) or e[0] == "dir" and e[1] in folders]


def entries(safe, files, rel):
    """The part of a survey at rel, with the folders that lead to it."""
    got = [e for e in files if safe.under(e[1], rel) or e[0] == "dir" and safe.under(rel, e[1])]
    if not any(safe.under(e[1], rel) for e in got):
        raise Stop(f"{rel} is empty, missing or never copied (.env files and .nobluff are left out)")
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


def real_modules(root, copy, rel):
    """A build may write into node_modules, so it gets a real copy and not a link."""
    to = copy / rel
    if to.is_symlink():
        to.unlink()
    elif to.is_dir():
        shutil.rmtree(to)
    shutil.copytree(root / rel, to, symlinks=True)
    for p in files_in(to):
        if p.is_symlink() and not Safety.under(os.path.realpath(p), str(copy)):
            p.unlink()  # it would lead a build out of the copy


def files_in(top):
    for base, dirs, names in os.walk(top):
        for d in [d for d in dirs if os.path.islink(os.path.join(base, d))]:
            dirs.remove(d)
            names.append(d)
        dirs[:] = [d for d in dirs if d not in JUNK]
        for n in names:
            yield Path(base, n)


def contents(top):
    out = {}
    for p in files_in(top):
        data = os.fsencode(os.readlink(p)) if p.is_symlink() else p.read_bytes() if p.is_file() else b""
        out[str(p.relative_to(top))] = hashlib.sha256(data).hexdigest()
    return out


class WrongOutput(Exception):
    pass


class Version:
    def __init__(self, label, root, sub, tmp, safe, ref, longest):
        self.label, self.root, self.cwd, self.safe = label, root, root / sub, safe
        env = safe.env(root, self.cwd)
        paths = dict.fromkeys([str(p) for p in (self.cwd, self.cwd / "src", root, root / "src")] + env["PYTHONPATH"].split(os.pathsep))
        self.env = {**env, "PYTHONPATH": os.pathsep.join(paths), "PYTHONHASHSEED": "0",
                    "PYTHONPYCACHEPREFIX": str(tmp / f"pyc_{root.name}"),
                    "NOBLUFF_REPO": str(safe.root), "NOBLUFF_REF": ref,
                    "NOBLUFF_PAD": "." * (longest - len(os.fsencode(ref)))}  # the size of the environment alone can shift timings
        self.log = tmp / f"log_{root.name}"
        self.started_with = set()

    def told(self, *texts):
        """Stop when a run was not a fair one because a variable was missing."""
        names = self.safe.missing(*texts)
        if names:
            raise Stop(f"the {self.label} version's output names {', '.join(names)}, which was left out, so this proves nothing. "
                       f"Pass a test value: --env {names[0]}=test")

    def new_files(self):
        return sorted({str(p.relative_to(self.root)) for p in files_in(self.root)} - self.started_with)


class Bench:
    def __init__(self, cmd, timeout, ignore):
        self.cmd, self.timeout, self.ignore = cmd, timeout, ignore

    def run(self, v, size, warm=False):
        """Return (output, {wall, cpu, mem}) for one run."""
        cmd = self.cmd + ([str(size)] if size is not None else [])
        # Warm-up runs fill the bytecode cache; timed runs only read it.
        env = {k: x for k, x in v.env.items() if k != "PYTHONDONTWRITEBYTECODE"}
        if not warm:
            env["PYTHONDONTWRITEBYTECODE"] = "1"
        late = threading.Event()
        with open(f"{v.log}.out", "wb+") as out, open(f"{v.log}.err", "wb+") as err:
            t0 = time.perf_counter()
            p = Safety.start(cmd, v.cwd, env, stdout=out, stderr=err)

            def end():
                late.set()
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)  # not Safety.stop, which would take the exit status from wait4
            timer = threading.Timer(self.timeout, end)
            timer.start()
            try:
                _, status, use = os.wait4(p.pid, 0)
                wall = time.perf_counter() - t0
                p.returncode = -os.WTERMSIG(status) if os.WIFSIGNALED(status) else os.WEXITSTATUS(status)
            finally:
                timer.cancel()
                Safety.stop(p)  # also stops anything it left running, which would slow the next run
            out.seek(0)
            err.seek(0)
            text, errors = out.read(), err.read()
        v.told(text.decode("utf-8", "replace"), errors.decode("utf-8", "replace"))
        if late.is_set() or p.returncode:
            at = f" at size {size}" if size is not None else ""
            what = f"ran past the {self.timeout:g}s limit" if late.is_set() else f"failed with exit code {p.returncode}"
            tail = errors.decode("utf-8", "replace").strip()[-800:]
            raise (NewBroke if v.label == "new" else Stop)(f"the {v.label} version {what}{at}" + (f"\n{tail}" if tail else ""))
        text = text.replace(os.fsencode(str(v.root)), b"<copy>").decode("utf-8", "replace")
        for rx in self.ignore:
            text = rx.sub("", text)
        mem = use.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
        return text, {"wall": wall, "cpu": use.ru_utime + use.ru_stime, "mem": mem}


def setup(cmd, v):
    code, out, _ = v.safe.run(v.safe.rewrite(cmd, v.root), v.cwd, v.env, SETUP_LIMIT)
    if code is None:
        raise Stop(f"--setup ran past {SETUP_LIMIT}s on the {v.label} version")
    if code:
        v.told(out)
        raise (NewBroke if v.label == "new" else Stop)(f"--setup failed on the {v.label} version\n{out[-800:]}")


def interval(old, new, alpha):
    """Bootstrap interval for median(new) / median(old), resampling pairs so shared drift cancels."""
    rng = random.Random(7)
    n = len(old)
    got = []
    for _ in range(RESAMPLES):
        pick = [rng.randrange(n) for _ in range(n)]
        got.append(median([new[i] for i in pick]) / median([old[i] for i in pick]))
    got.sort()
    lo = got[int(alpha / 2 * RESAMPLES)]
    hi = got[min(RESAMPLES - 1, int((1 - alpha / 2) * RESAMPLES))]
    return lo, median(new) / median(old), hi


def judge(lo, mid, hi, noise, least):
    """least and noise are fractions. A settled difference has its whole likely range past both."""
    bar = 1 + max(least, noise)
    if hi < 1 and mid <= 1 / bar:
        return "FASTER" if hi <= 1 / bar else "FASTER?"
    if lo > 1 and mid >= bar:
        return "SLOWER" if lo >= bar else "SLOWER?"
    if lo > 1 / (1 + least) and hi < 1 + least:
        return "SAME"
    return "UNCLEAR"


WORDS = {"FASTER": "faster", "SLOWER": "slower", "FASTER?": "probably faster but only just past the limit",
         "SLOWER?": "probably slower but only just past the limit", "SAME": "no real difference",
         "UNCLEAR": "unclear", "NOISY": "too noisy to tell"}


def overall(kinds, sizes, claim):
    """Turn one result per size into (headline, exit code). The headline accounts for every size."""
    has, last = set(kinds), kinds[-1]
    if "SLOWER" in has:
        word, code = "MIXED" if has & {"FASTER", "FASTER?"} else "SLOWER", 1
    elif has & {"NOISY", "SLOWER?"} or (claim == "not-slower" and "UNCLEAR" in has):
        word, code = "NOT SETTLED", 2
    elif claim == "not-slower":
        word, code = "NOT SLOWER", 0
    elif last == "FASTER":
        word, code = "FASTER", 0
    elif last in ("FASTER?", "UNCLEAR"):
        word, code = "NOT SETTLED", 2
    elif has & {"FASTER", "FASTER?"}:
        word, code = "NO GAIN AT THE LARGEST SIZE", 1
    else:
        word, code = "NOT FASTER", 1
    if len(kinds) == 1:
        return word if word in ("FASTER", "SLOWER") else f"{word}: {WORDS[last]}", code
    parts = [f"{WORDS[k]} at size {', '.join(str(s) for s, x in zip(sizes, kinds) if x == k)}" for k in WORDS if k in has]
    return f"{word}: {'; '.join(parts)}", code


def ms(t):
    return f"{t:.2f} s" if t >= 1 else f"{t * 1000:.0f} ms" if t >= 0.01 else f"{t * 1000:.1f} ms"


def first_difference(a, b):
    a, b = a.splitlines(), b.splitlines()
    rows = [tuple(s[i] if i < len(s) else "(nothing)" for s in (a, b)) for i in range(max(len(a), len(b)))]
    off = [i for i, (x, y) in enumerate(rows) if x != y]
    if not off:
        return "only in line endings"
    x, y = rows[off[0]]
    at = max(0, next((j for j, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y))) - 60)
    out = f"line {off[0] + 1} is the first of {len(off)} that differ\n   old: {'...' * bool(at)}{x[at:at + 200]}\n   new: {'...' * bool(at)}{y[at:at + 200]}"
    if all(re.search(r"\b[0-9a-f]{16,}\b", z) for z in (x, y)):
        out += "\n   These look like checksums. Print the rows themselves at a small size to see what changed."
    return out


def span(t):
    t = max(1, round(t))
    return f"{t}s" if t < 90 else f"{t // 60}m {t % 60:02d}s" if t < 5400 else f"{t / 3600:.1f}h"


class Plan:
    """How long the whole run takes, from the first run of each version at each size."""
    def __init__(self, a, begun):
        self.a, self.begun, self.cost, self.left = a, begun, {}, {}

    def saw(self, size, who, seconds):
        self.cost.setdefault(size, {}).setdefault(who, []).append(seconds)

    def round(self, size):
        """One set of the four timed runs: old, old again, and old against new."""
        c = self.cost[size]
        return 3 * median(c["old"]) + median(c["new"])

    def expect(self, size, sets=None):
        c = self.cost[size]
        warm = (self.a.warmup - 1) * (2 * median(c["old"]) + median(c["new"])) if sets is None else 0
        self.left[size] = warm + self.round(size) * (self.a.runs if sets is None else sets)

    def total(self):
        return time.monotonic() - self.begun + sum(self.left.values())

    def say(self, text):
        print(text, file=sys.stderr, flush=True)


def timed(bench, plan, v, size, warm=False):
    t = time.monotonic()
    text, m = bench.run(v, size, warm)
    plan.saw(size, v.label, max(time.monotonic() - t, m["wall"]))  # with the time to start and clean up
    return text, m


def checker(old, new, truth, at, a, wrong):
    def check(v, text):
        if text == truth:
            return
        if v is not new:
            raise Stop(f"the old version's output changes between runs{at}, {first_difference(truth, text)}\n"
                       "fix the seed or clock in the workload, or drop the changing part with --ignore 'regex'")
        if not wrong:
            wrong.append(first_difference(truth, text))
        if not a.keep_timing:
            raise WrongOutput
    return check


def first_runs(bench, plan, old, dup, new, size, a):
    """The first warm-up of each version. It checks the output and shows how long a run takes."""
    at = "" if size is None else f" at size {size}"
    truth, _ = timed(bench, plan, old, size, True)
    if not truth.strip():
        raise Stop(f"the workload printed nothing{at}, so a wrong answer would go unseen; print the result")
    wrong = []
    check = checker(old, new, truth, at, a, wrong)
    try:
        for v in (dup, new):
            check(v, timed(bench, plan, v, size, True)[0])
    except WrongOutput:
        pass
    else:
        plan.expect(size)
    return truth, wrong


def noise_of(x, y, metric, alpha):
    lo, _, hi = interval(*([max(m[metric], 1e-6) for m in g] for g in (x, y)), alpha)
    return max(hi, 1 / lo) - 1


def too_noisy(x, y, a, factor=1.0):
    """Will the old version against itself stay past the noise limit after all runs? Noise shrinks with the
    square root of their number. Returns {metric: noise after all runs}, or None when a verdict is still possible."""
    scale = math.sqrt(len(x) / a.runs)
    seen = {k: noise_of(x, y, k, a.alpha) * scale for k in ("wall", "cpu")}
    limit = factor * a.max_noise / 100
    if seen[a.metric] <= limit:
        return None
    busy = median(m["cpu"] for m in x + y) >= 0.4 * median(m["wall"] for m in x + y)
    return None if a.metric == "wall" and busy and seen["cpu"] <= limit else {**seen, "busy": busy}


def advice(plan, size, noise, seconds, a):
    """What helps against noise, with what it costs."""
    at = "" if size is None else f" at size {size}"
    runs = max(a.runs + 5, math.ceil(a.runs * (noise / (a.max_noise / 100)) ** 2 * 1.2))
    more = plan.round(size) * runs
    out = [f"more work per run: one run of the old version took {ms(seconds)}{at}. " + (
        f"Aim for {ms(max(2.0, 4 * seconds))}, with a larger size or by repeating the call inside the workload" if seconds < 5 else "That is already long, so try the other two first")]
    with contextlib.suppress(OSError, AttributeError):
        load, cores = os.getloadavg()[0], os.cpu_count() or 1
        out.append(f"fewer other programs: the load is {load:.1f} on {cores} core{'s' * (cores > 1)}" + (", so other work is competing. Wait for it or stop it" if load > max(1.5, 0.75 * cores) else ""))
    out.append(f"more runs: --runs {runs} should bring {noise:.0%} noise under the {a.max_noise:g}% limit, in about {span(more)}{at}" + (", which is a lot; try the others first" if more > 1200 else ""))
    return out


def measure(bench, plan, old, dup, new, size, a, truth, wrong):
    """Time one size. "wrong" holds the first difference in output, if any."""
    at = "" if size is None else f" at size {size}"
    check = checker(old, new, truth, at, a, wrong)

    def turns(x, y, look=None):
        got = {"x": [], "y": []}
        for i in range(a.runs):
            for k, v in (("x", x), ("y", y)) if i % 2 == 0 else (("y", y), ("x", x)):
                text, m = timed(bench, plan, v, size)
                check(v, text)
                got[k].append(m)
            if look and look(got["x"], got["y"]):
                break
        return got["x"], got["y"]

    hopeless = []

    def look(x, y):
        """Stop early when no verdict can come of this. Halfway, when all these runs are done, that is certain."""
        n = len(x)
        if n not in (EARLY, a.runs):
            return False
        was = plan.total()
        plan.expect(size, a.runs - n + a.runs)
        if n == EARLY and plan.total() > 1.25 * was:
            plan.say(f"runs take longer than the first ones did: now roughly {span(plan.total())} in all")
        bad = too_noisy(x, y, a, 1.0 if n == a.runs else 1.5)
        if bad:
            hopeless.append(bad)
        elif n < a.runs and too_noisy(x, y, a):
            seen = too_noisy(x, y, a)[a.metric]
            plan.say(f"noisy so far{at}: heading for {seen:.0%}, limit {a.max_noise:g}%. It may not settle. What helps:")
            for line in advice(plan, size, seen, median(m["wall"] for m in x + y), a):
                plan.say(f"   - {line}")
        return bool(bad)

    try:
        plan.say(f"measuring{at}, roughly {span(plan.left[size])} of the {span(plan.total())} in all")
        for _ in range(a.warmup - 1):
            for v in (old, dup, new):
                check(v, timed(bench, plan, v, size, True)[0])
        same = turns(old, dup, look)
        if hopeless:
            seen, runs = hopeless[0], same[0] + same[1]
            plan.left[size] = 0
            r = {"kind": "NOISY", "by": a.metric, "noise": seen[a.metric], "early": len(same[0]), "output": truth, "wrong": wrong[0] if wrong else None,
                 **{f"old_{k}": median(m[k] for m in runs) for k in ("wall", "cpu", "mem")}}
            if a.metric == "wall":
                r["no_cpu"] = f"its noise is {seen['cpu']:.0%}" if seen["busy"] else "the work isn't mostly one-core computing"
            return r
        real = turns(old, new)
        plan.left[size] = 0
    except WrongOutput:
        return {"wrong": wrong[0]}
    pick = lambda runs, k: [max(m[k], 1e-6) for m in runs]
    med = {f"{who}_{k}": median(pick(g, k)) for who, g in zip(("old", "new"), real) for k in ("wall", "cpu", "mem")}

    def verdict(metric):
        noise = noise_of(*same, metric, a.alpha)
        lo, mid, hi = interval(*(pick(g, metric) for g in real), a.alpha)
        kind = "NOISY" if noise > a.max_noise / 100 else judge(lo, mid, hi, noise, a.min_effect / 100)
        return {"by": metric, "kind": kind, "noise": noise, "lo": lo, "mid": mid, "hi": hi}

    res = verdict(a.metric)
    if a.metric == "wall" and (res["kind"] == "NOISY" or (res["kind"] == "UNCLEAR" and res["noise"] > a.min_effect / 100)):
        cpu = verdict("cpu")
        # CPU time stands in for wall time only if the work is mostly computing, on one core.
        busy = all(0.4 <= med[w + "_cpu"] / med[w + "_wall"] <= 1.2 for w in ("old", "new"))
        clash = (cpu["kind"] == "FASTER" and res["lo"] > 1) or (cpu["kind"] == "SLOWER" and res["hi"] < 1)
        if busy and not clash and cpu["kind"] in ("FASTER", "SLOWER", "SAME"):
            res = {**cpu, "wall_noise": res["noise"]}
        else:
            res["no_cpu"] = ("the work isn't mostly one-core computing" if not busy else "it points the other way" if clash
                             else f"CPU result is {WORDS[cpu['kind']]}, noise {cpu['noise']:.0%}")
    return {**res, "output": truth, "wrong": wrong[0] if wrong else None, **med}


def show(size, r, a):
    head = "" if size is None else f"size {size}: "
    label = {"SAME": "NO REAL DIFFERENCE", "NOISY": "TOO NOISY", "FASTER?": "PROBABLY FASTER, only just past the limit",
             "SLOWER?": "PROBABLY SLOWER, only just past the limit"}.get(r["kind"], r["kind"])
    if "early" in r:
        print(f"{head}TOO NOISY, stopped after {2 * r['early']} of {4 * a.runs} timed runs. The new version was not timed")
        print(f"   medians: wall {ms(r['old_wall'])}, CPU {ms(r['old_cpu'])} (old version only)")
        print(f"   noise check: old against itself would still differ by up to {r['noise']:.0%} after all runs, limit {a.max_noise:g}%")
        if "no_cpu" in r:
            print(f"   CPU time can't stand in: {r['no_cpu']}")
        return
    if "wall_noise" in r:
        label += f" by CPU time (wall time too noisy: {r['wall_noise']:.0%})"
    print(f"{head}{label}  new takes {r['mid']:.0%} of the old {r['by']} time (likely {r['lo']:.0%} to {r['hi']:.0%})")
    print(f"   medians: wall {ms(r['old_wall'])} -> {ms(r['new_wall'])}, CPU {ms(r['old_cpu'])} -> {ms(r['new_cpu'])}, "
          f"peak memory {memory(r)}")
    print(f"   noise check: old against itself differed by up to {r['noise']:.0%}" + (f", limit {a.max_noise:g}%" if r["kind"] == "NOISY" else ""))
    if "no_cpu" in r:
        print(f"   CPU time can't stand in: {r['no_cpu']}")


def floor():
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024) * 1.1


def memory(r):
    f = floor()
    mb = lambda b: f"under {f / 1e6:.0f} MB" if b <= f else f"{b / 1e6:.0f} MB"
    return f"{mb(r['old_mem'])} -> {mb(r['new_mem'])}"


def notes(sizes, res, startup, old, new, a):
    out = []
    timed = [(s, r) for s, r in zip(sizes, res) if "early" not in r]
    if not timed:
        return out
    res = [r for _, r in timed]
    if any("wall_noise" in r for r in res):
        out.append("some verdicts use CPU time because wall time was too noisy. CPU time can't see waiting on disk, network or locks")
    for s, r in timed:
        at = "" if s is None else f" at size {s}"
        if r["new_mem"] > max(1.2 * r["old_mem"], floor()):
            out.append(f"peak memory went up{at}: {memory(r)}")
        if r["by"] == "wall" and r["kind"] in ("FASTER", "FASTER?") and r["new_cpu"] > 1.2 * r["old_cpu"]:
            out.append(f"CPU time went up{at}, so the gain comes from using more cores. A busy server may not see it")
    last = res[-1]
    was, now = last["old_" + last["by"]], last["new_" + last["by"]]
    if startup:
        begin = startup[last["by"]]
        work = max(0, was - begin["old"])
        if work < max(ENOUGH, begin["old"]):
            out.append(f"too little work: beyond start-up, the old version did only {ms(work)} at the largest size (start-up {ms(begin['old'])}). "
                       f"Aim for {ENOUGH} s or more, and more than start-up, or you are timing imports")
        elif now < 2 * begin["new"]:
            out.append("the new version is now mostly start-up at the largest size, so the change to the work itself is larger than shown")
        small = [str(s) for s, r in timed[:-1] if r["old_" + r["by"]] < 2 * startup[r["by"]]["old"]]
        if small:
            out.append(f"mostly start-up at size {', '.join(small)}, so those results say little about the work")
    elif was < ENOUGH:
        out.append(f"the old version ran for only {ms(was)}, including start-up and imports. Use a bigger workload, and --startup-size to see the split")
    if len(timed) > 1:
        texts = {r["output"] for _, r in timed}
        if len(texts) == 1:
            out.append("the output was the same at every size. Check that the workload uses its argument and prints the real result")
        by = "cpu" if any(r["by"] == "cpu" for r in res) else "wall"  # one clock throughout, or the steps don't compare
        net = lambda r, who: max(r[f"{who}_{by}"] - (startup[by][who] if startup else 0), 1e-6)
        print(f"growth in {by} time" + (", start-up taken off:" if startup else ":"))
        for (s1, r1), (s2, r2) in zip(timed, timed[1:]):
            step = s2 / s1
            power = {w: math.log(net(r2, w) / net(r1, w)) / math.log(step) for w in ("old", "new")}
            print(f"   size {s1} -> {s2} ({step:.3g}x more): old time {net(r2, 'old') / net(r1, 'old'):.3g}x, "
                  f"new time {net(r2, 'new') / net(r1, 'new'):.3g}x (about n^{power['old']:.1f} and n^{power['new']:.1f})")
        gap = power["new"] - power["old"]
        if r1["by"] == r2["by"] and "NOISY" not in (r1["kind"], r2["kind"]) and r2["mid"] < 1 and r2["lo"] > r1["hi"] and gap > 0.1:
            cross = s2 * (net(r2, "old") / net(r2, "new")) ** (1 / gap)
            if s2 < cross < 1000 * s2:
                out.append(f"the lead shrinks as inputs grow. On this trend the new version loses from about size {float(f'{cross:.1g}'):.0f}; test there")
    left = new.new_files()
    if left:
        both = " Both versions do this." if old.new_files() else " The old version doesn't."
        out.append(f"the new version leaves files behind ({', '.join(left[:3])}). Later runs may read them instead of doing the work.{both}")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("workload", help=f"script ending in {', '.join(RUN)}; gets the size as its one argument and prints the result")
    ap.add_argument("--old", required=True, metavar="REF", help="git ref to compare against")
    ap.add_argument("--new", default="working", metavar="REF", help="git ref, or 'working' for the current files (default)")
    ap.add_argument("--sizes", type=int, nargs="+", metavar="N", help="input sizes, for example 100 1000 10000")
    ap.add_argument("--startup-size", type=int, metavar="N", help="a size with almost no work, such as 0, to measure start-up and imports")
    ap.add_argument("--runs", type=int, default=15, help="timed runs per version and size (default 15, at least 7)")
    ap.add_argument("--warmup", type=int, default=2, help="untimed runs first (default 2, at least 1)")
    ap.add_argument("--min-effect", type=float, default=5, metavar="PCT", help="smallest change that counts, in percent (default 5)")
    ap.add_argument("--max-noise", type=float, default=25, metavar="PCT", help="draw no conclusion above this noise, in percent (default 25)")
    ap.add_argument("--claim", choices=["faster", "not-slower"], default="faster", help="what has to be true for exit 0")
    ap.add_argument("--metric", choices=["wall", "cpu"], default="wall", help="what decides (default wall, with cpu as a stand-in when wall is too noisy)")
    ap.add_argument("--setup", metavar="CMD", help="build command to run in each copy first, not timed; node_modules is copied for it")
    ap.add_argument("--data", action="append", default=[], metavar="PATH", help="file or folder to copy into both versions, such as ignored test data")
    ap.add_argument("--ignore", action="append", default=[], metavar="REGEX", help="part of the output to leave out of the comparison")
    ap.add_argument("--keep-timing", action="store_true", help="when outputs differ, still time both versions; the exit code stays 1")
    ap.add_argument("--timeout", type=float, default=60, help="seconds for one run (default 60)")
    Safety.options(ap)
    a = ap.parse_args()
    plan = Plan(a, time.monotonic())

    w = Path(a.workload).resolve()
    if not w.is_file() or w.suffix not in RUN:
        raise Stop(f"the workload must be a file ending in {', '.join(RUN)}")
    if not shutil.which(RUN[w.suffix][0]):
        raise Stop(f"{RUN[w.suffix][0]} is not installed")
    if a.runs < 7 or a.warmup < 1:
        raise Stop("need at least 7 runs and 1 warm-up")
    if a.min_effect <= 0 or a.max_noise <= 0 or a.timeout <= 0:
        raise Stop("--min-effect, --max-noise and --timeout must be above 0")
    sizes = sorted(set(a.sizes)) if a.sizes else [None]
    if a.sizes and sizes[0] < 1:
        raise Stop("sizes must be 1 or more")
    if a.startup_size is not None and not a.sizes:
        raise Stop("--startup-size needs --sizes")
    try:
        ignore = [re.compile(x) for x in a.ignore]
    except re.error as e:
        raise Stop(f"bad --ignore: {e}")
    a.alpha = 0.05 / len(sizes)  # more sizes means more chances of a fluke
    here = Path.cwd().resolve()
    root = Path(os.fsdecode(git(here, "rev-parse", "--show-toplevel")).rstrip("\n")).resolve()
    sub = here.relative_to(root)

    def stop(message):
        raise Stop(message)
    safe = Safety(root, a, stop)
    survey = safe.survey()
    data = [e for d in a.data for e in entries(safe, survey, safe.inside(d, "--data"))]
    old_files = safe.git_files(a.old)
    new_files = listed(root, survey) if a.new == "working" else safe.git_files(a.new)
    modules = [rel for kind, rel, _ in survey if kind == "deps" and Path(rel).name == "node_modules"] if a.setup else []
    built = [("file", str(p.relative_to(root)), p.stat().st_size) for rel in modules for p in files_in(root / rel) if p.is_file() and not p.is_symlink()]
    safe.check_size([(old_files, 2), (new_files, 1), (data + built, 3)])

    with safe.temp("speed-") as t:
        script = f"_nobluff_workload{w.suffix}"
        vs, longest = [], max(len(os.fsencode(x)) for x in (a.old, a.new))
        # Same-length folder names, because path length alone can shift timings.
        for label, folder, ref, files in (("old", "old", a.old, old_files), ("old", "dup", a.old, old_files), ("new", "new", a.new, new_files)):
            top = t / folder
            safe.copy(top, files) if ref == "working" else safe.git_copy(ref, top, files)
            add(safe, top, data)
            safe.target(top, sub / script).parent.mkdir(parents=True, exist_ok=True)
            vs.append(Version(label, top, sub, t, safe, ref, longest))
        old, dup, new = vs
        was, now = contents(old.root), contents(new.root)
        changed = {f for f in was.keys() | now.keys() if was.get(f) != now.get(f)}
        # The workload itself is shared, so a change to it is not a change to the code.
        if not changed - {str(w.relative_to(root)) if root in w.parents else ""}:
            raise Stop("both versions have the same files, so there is nothing to compare"
                       + (" (ignored files are not copied; see --data)" if a.new == "working" else ""))
        for v in vs:
            shutil.copy(w, safe.target(v.root, sub / script))
            for rel in modules:
                if (v.root / rel).parent.is_dir():
                    real_modules(root, v.root, rel)
            if a.setup:
                setup(a.setup, v)
            v.started_with = {str(p.relative_to(v.root)) for p in files_in(v.root)}

        print(f"old: {a.old}   new: {'working files' if a.new == 'working' else a.new}   {a.runs} timed runs each, taking turns")
        bench = Bench(RUN[w.suffix] + [script], a.timeout, ignore)
        startup = None
        if a.startup_size is not None:
            got = {"old": [], "new": []}
            for i in range(6):
                for v in (old, new):
                    m = bench.run(v, a.startup_size, i == 0)[1]
                    if i:
                        got[v.label].append(m)
            startup = {k: {who: median(m[k] for m in got[who]) for who in got} for k in ("wall", "cpu")}
            print(f"start-up (size {a.startup_size}): old {ms(startup[a.metric]['old'])}, new {ms(startup[a.metric]['new'])}")
        begun = {}
        for s in sizes:  # all sizes first, so that the estimate covers the whole run
            begun[s] = first_runs(bench, plan, old, dup, new, s, a)
            if begun[s][1] and not a.keep_timing:
                break
        else:
            each = a.warmup * 3 + a.runs * 4
            plan.say(f"the whole run takes roughly {span(plan.total())}: {len(sizes)} size{'s' * (len(sizes) > 1)}, {each} runs each with warm-up. {span(time.monotonic() - plan.begun)} of it is done")
        res = []
        for s in sizes if len(plan.left) == len(sizes) else [s]:  # wrong output at any size is reported at once
            r = measure(bench, plan, old, dup, new, s, a, *begun[s]) if s in plan.left else {"wrong": begun[s][1][0]}
            if r["wrong"]:
                print(f"\nWRONG OUTPUT{'' if s is None else f' at size {s}'}: the versions disagree, {r['wrong']}")
                if not a.keep_timing:
                    print("Stopped before timing it. Fix this first, or time a workload where both agree. --keep-timing times it anyway.")
                    return 1
            show(s, r, a)
            res.append(r)
        extra = notes(sizes, res, startup, old, new, a)
        if LOCKS & {Path(f).name for f in changed}:
            extra.append("dependency files changed, but both versions ran with the packages installed now")
        if str(root) in w.read_text("utf-8", "replace"):
            extra.append("the workload names the real project folder. Both runs may have loaded the same code from there")
        if ignore:
            extra.append(f"left out of the output check: {', '.join(a.ignore)}")
    for n in extra:
        print(f"!  {n}")
    line, code = overall([r["kind"] for r in res], sizes, a.claim)
    wrong = [str(s) for s, r in zip(sizes, res) if r["wrong"]]
    if wrong:
        where = "" if sizes == [None] else f" at size {', '.join(wrong)}"
        print(f"\nWRONG OUTPUT{where}. Timing only, for versions that don't do the same work: {line}")
        print("This is not a speed-up yet. Time a workload where both versions agree.")
        return 1
    print(f"\n{line}\nOutput matched on every run.")
    if code == 2:
        noisy = [(s, r) for s, r in zip(sizes, res) if r["kind"] == "NOISY"]
        print("What helps, most useful first:" if noisy else "To get a clearer answer: close other work, use a longer workload, or raise --runs"
              f" (--runs {2 * a.runs} takes about {span(sum(map(plan.round, sizes)) * 2 * a.runs)}). Say how many times you ran it.")
        if noisy:
            s, r = noisy[-1]
            for line in advice(plan, s, r["noise"], r["old_wall"], a):
                print(f"   - {line}")
            print("Say how many times you ran it.")
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except NewBroke as e:
        print(f"\nNEW VERSION BROKE: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("stopped before finishing", file=sys.stderr)
        sys.exit(2)
    except Exception as e:  # an unexpected crash must not look like a finding
        print(f"error: {e if isinstance(e, Stop) else repr(e)}", file=sys.stderr)
        sys.exit(2)
