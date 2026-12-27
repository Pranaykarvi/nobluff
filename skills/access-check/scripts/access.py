#!/usr/bin/env python3
"""Check who can see and change what in your own app, running on your own machine.

  access.py routes [folder]    list the routes found in the code (approximate)
  access.py run spec.json      run every actor against every request
  access.py run spec.py        the same, with SPEC and an optional request() adapter

The app must be on localhost, 127.0.0.1, ::1, *.localhost or *.test. Nothing else is accepted.
Exit 0: every answer matched the spec. 1: at least one did not. 2: could not check.
Standard library only.
"""
import gzip
import html
import http.client
import importlib.util
import ipaddress
import json
import socket
import ssl
import zlib
from urllib.parse import urlencode, urlsplit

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

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
REFUSED = (401, 403, 404)
ANSWERS = ("allow", "only-own", "not-listed", "deny")
SPEC_KEYS = {"base", "start", "ready", "wait", "root", "in_place", "env", "actors", "setup", "requests", "skip_routes"}
ACTOR_KEYS = {"login", "headers", "marker", "sees"}
STEP_KEYS = {"as", "method", "path", "headers", "body", "form", "save"}
REQUEST_KEYS = {"name", "method", "path", "headers", "body", "form", "owner", "expect", "contains", "values", "may_show",
                "read_only", "verify", "reset", "before", "after", "nobody"}
LINKED = {"node_modules", ".venv", "venv"}
SKIPPED = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".tox"}
SHELL = os.environ  # what {env:NAME} in a spec reads
DB_KEY = re.compile(r"(DATABASE|SUPABASE|POSTGRES|MYSQL|MONGO|REDIS|(^|_)DB|^PG)\w*(URL|URI|HOST|DSN)$|^(PGHOST|DATABASE)$", re.I)


class Stop(Exception):
    """The check could not be done."""


class NoAnswer(Exception):
    """One request got no usable answer."""


# ---------------------------------------------------------------- hosts

def local_name(host):
    host = (host or "").lower()
    return host in ("localhost", "127.0.0.1", "::1") or bool(re.fullmatch(r"([a-z0-9_-]+\.)+(localhost|test)", host))


def loopback(ip):
    try:
        return ipaddress.ip_address(ip.split("%")[0]).is_loopback
    except ValueError:
        return False


def parse_base(base):
    try:
        u = urlsplit(base)
        port = u.port
    except (ValueError, TypeError, AttributeError):
        raise Stop(f"base is not a valid address: {base!r}")
    if u.scheme not in ("http", "https") or u.username or u.password or not local_name(u.hostname):
        raise Stop(f"refused: {u.hostname or base!r} is not this machine. Only localhost, 127.0.0.1, ::1, *.localhost and *.test are accepted.")
    if u.path.strip("/") or u.query or u.fragment:
        raise Stop("base must be only scheme, host and port; put the rest in each path")
    return u.scheme, u.hostname, port or (443 if u.scheme == "https" else 80)


def addresses(host):
    """A .test name can point anywhere, so look it up and insist on this machine."""
    if host in ("127.0.0.1", "::1"):
        return [host]
    if host == "localhost" or host.endswith(".localhost"):
        return ["127.0.0.1", "::1"]
    try:
        found = sorted({i[4][0] for i in socket.getaddrinfo(host, None)})
    except OSError:
        raise Stop(f"{host} does not resolve; add it to /etc/hosts as 127.0.0.1")
    if not all(loopback(ip) for ip in found):
        raise Stop(f"refused: {host} resolves to {', '.join(found)}, which is not this machine")
    return found


def remote_databases(root, env):
    """A local app wired to a shared database would have real rows changed by this check."""
    seen = {k: ("your shell", v) for k, v in os.environ.items()}
    for name in (".env", ".env.development", ".env.test", ".env.local", ".env.development.local"):
        p = root / name
        if p.is_file():
            for m in re.finditer(r"^\s*(?:export\s+)?(\w+)\s*=\s*(.*?)\s*$", p.read_text("utf-8", "replace"), re.M):
                seen[m.group(1)] = (name, m.group(2).strip("'\""))
    seen.update((k, ("env in the spec", str(v))) for k, v in env.items())
    bad = []
    for key, (where, value) in seen.items():
        if not DB_KEY.search(key):
            continue
        if "://" in value:
            try:
                host = urlsplit(value).hostname
            except ValueError:
                continue
        else:
            host = value if re.fullmatch(r"[\w.-]+", value) and "HOST" in key.upper() else None
        if host and "." in host and not (local_name(host) or loopback(host) or host in ("0.0.0.0", "host.docker.internal")):
            bad.append(f"{key} ({where}) points at {host}")
    return bad


# ---------------------------------------------------------------- talking to the app

class Reply:
    def __init__(self, status, headers, body):
        self.status = int(status)
        self.headers = [(str(k), str(v)) for k, v in (headers.items() if hasattr(headers, "items") else headers or [])]
        raw = body.encode() if isinstance(body, str) else bytes(body or b"")
        kind = (self.header("content-encoding") or "identity").lower()
        try:
            if kind == "gzip":
                raw = gzip.decompress(raw)
            elif kind == "deflate":
                raw = zlib.decompress(raw)
            elif kind != "identity" and raw:
                raise NoAnswer(f"the body is compressed with {kind}, which this script can't read")
        except (OSError, EOFError, zlib.error):
            raise NoAnswer("the compressed body could not be read")
        self.text = raw.decode("utf-8", "replace")

    def header(self, name):
        return next((v for k, v in self.headers if k.lower() == name.lower()), None)

    @property
    def ok(self):
        return 200 <= self.status < 300

    def json(self):
        try:
            return json.loads(self.text)
        except ValueError:
            return None

    def short(self):
        return " ".join(self.text.split())[:90] or "(empty body)"


def http_sender(scheme, host, port, ips, timeout):
    def send(method, path, headers, body):
        last = None
        for ip in ips:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            try:
                conn.sock = socket.create_connection((ip, port), timeout=timeout)
            except OSError as e:
                last = e
                continue
            try:
                if scheme == "https":
                    ctx = ssl.create_default_context()
                    ctx.check_hostname = False      # local certificates are self-signed; the address is loopback
                    ctx.verify_mode = ssl.CERT_NONE
                    conn.sock = ctx.wrap_socket(conn.sock, server_hostname=host)
                default = 443 if scheme == "https" else 80
                name = f"[{host}]" if ":" in host else host
                headers = {"Host": name if port == default else f"{name}:{port}", **headers}
                conn.request(method, path, body=body, headers=headers)
                r = conn.getresponse()
                return Reply(r.status, r.getheaders(), r.read())
            except socket.timeout:
                raise NoAnswer(f"no answer in {timeout}s")
            except (OSError, http.client.HTTPException, ValueError) as e:
                raise NoAnswer(f"{type(e).__name__}: {e}")
            finally:
                conn.close()
        raise NoAnswer(f"could not connect: {last}")
    return send


def adapter_sender(fn):
    def send(method, path, headers, body):
        try:
            return Reply(*fn(method, path, headers, body))
        except NoAnswer:
            raise
        except Exception as e:
            raise NoAnswer(f"request() raised {type(e).__name__}: {e}")
    return send


class Actor:
    def __init__(self, name, d):
        self.name, self.d = name, d
        self.signed_in = bool(d.get("login") or d.get("headers"))
        m = d.get("marker") or []
        self.markers = [m] if isinstance(m, str) else list(m)
        self.vars, self.jar = {"actor": name}, {}

    def keep_cookies(self, reply):
        for k, v in reply.headers:
            if k.lower() != "set-cookie":
                continue
            first, _, rest = v.partition(";")
            name, _, value = first.partition("=")
            if not value or re.search(r"max-age\s*=\s*(0|-)|expires=[^;]*\b(1970|1969)\b", rest, re.I):
                self.jar.pop(name.strip(), None)
            else:
                self.jar[name.strip()] = value.strip()


ID_LIKE = re.compile(r"(^|_)(id|uuid|key|version|page|limit|offset|size|status|code|year|port|ts|time|timestamp)$|(Id|_at|At)$")
TOTAL = re.compile(r"(?i)total|count|sum(?!mary)|average|avg|balance|revenue|amount|spend|usage")


def holds(text, markers):
    """Seeded rows can hold spaces, accents and &, which JSON and HTML write differently."""
    return any(m.lower() in text for m in markers)


def readable(reply):
    seen = [reply.text, html.unescape(reply.text)]
    data = reply.json()
    if data is not None:
        seen.append(json.dumps(data, ensure_ascii=False))
    return "\n".join(seen).lower()


def bare_numbers(reply, marked):
    """Numbers that could mix in someone else's data. Beside marked rows, only totals outside the rows count."""
    data = reply.json()
    if data is None:
        return sorted({m.lower() for m in re.findall(r"(?i)\b(total|count|balance|revenue|average)\b(?=[^\w<]{0,5}(?:<[^>]*>\s*){0,3}[^\w<]{0,3}\d)", reply.text)})
    out = []
    for k, v in flat(data).items():
        last = re.split(r"[.\[\]]+", k.rstrip("]"))[-1]
        if type(v) not in (int, float) and not (isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v) and TOTAL.search(last)):
            continue
        if ID_LIKE.search(last) or marked and ("[" in k or not TOTAL.search(last)):
            continue
        out.append(k)
    return out


def per_actor(x, who):
    return x.get(who, x.get("others")) if isinstance(x, dict) else x


SLOT = re.compile(r"\{(env:)?([A-Za-z_]\w*)\}")


def fill(x, names, strict):
    if isinstance(x, dict):
        return {k: fill(v, names, strict) for k, v in x.items()}
    if isinstance(x, list):
        return [fill(v, names, strict) for v in x]
    if not isinstance(x, str):
        return x

    def look(m):
        source = SHELL if m.group(1) else names
        if m.group(2) not in source:
            if strict or m.group(1):
                raise Stop(f"nothing saved under {m.group(0)}, used in {x!r}")
            return m.group(0)
        return source[m.group(2)]
    whole = SLOT.fullmatch(x)
    return look(whole) if whole else SLOT.sub(lambda m: str(look(m)), x)


def pick(reply, how):
    if how.startswith("regex:"):
        m = re.search(how[6:], reply.text)
        return (m.group(1) if m.groups() else m.group(0)) if m else None
    if how.startswith("header:"):
        return reply.header(how[7:])
    if how.startswith("cookie:"):
        for k, v in reply.headers:
            if k.lower() == "set-cookie" and v.startswith(how[7:] + "="):
                return v.split(";")[0].split("=", 1)[1]
        return None
    x = reply.json()
    for part in how.split("."):
        if isinstance(x, list) and part.isdigit() and int(part) < len(x):
            x = x[int(part)]
        elif isinstance(x, dict):
            x = x.get(part)
        else:
            return None
    return x


class Client:
    def __init__(self, send, actors):
        self.send, self.actors, self.saved = send, actors, {}

    def render(self, actor, d, signing_in=False):
        names = {**self.saved, **actor.vars}
        path = fill(d["path"], names, True)
        heads = {} if signing_in else dict(actor.d.get("headers") or {})
        heads = {str(k): str(v) for k, v in fill({**heads, **(d.get("headers") or {})}, names, True).items()}
        body = None
        if "form" in d:
            body = urlencode(fill(d["form"], names, False), doseq=True).encode()
            heads.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif "body" in d:
            b = fill(d["body"], names, False)
            body = b.encode() if isinstance(b, str) else json.dumps(b).encode()
            if not isinstance(b, str):
                heads.setdefault("Content-Type", "application/json")
        for k, v in heads.items():
            if k.lower() == "host" and not local_name(urlsplit("//" + v).hostname):
                raise Stop(f"refused: Host header {v!r} is not a local name")
        return d.get("method", "GET").upper(), str(path), heads, body

    def do(self, who, d, signing_in=False):
        actor = self.actors[who]
        method, path, heads, body = self.render(actor, d, signing_in)
        if actor.jar and not any(k.lower() == "cookie" for k in heads):
            heads["Cookie"] = "; ".join(f"{k}={v}" for k, v in actor.jar.items())
        heads.setdefault("Accept-Encoding", "identity")
        reply = self.send(method, path, heads, body)
        if actor.signed_in:
            actor.keep_cookies(reply)
        return reply

    def prepare(self, spec):
        """Sign everyone in and run setup, from nothing."""
        self.saved.clear()
        for who, actor in self.actors.items():
            actor.vars, actor.jar = {"actor": who}, {}
            for step in as_list(actor.d.get("login")):
                self.step(who, step, actor.vars, signing_in=True)
        for step in as_list(spec.get("setup")):
            self.step(step["as"], step, self.saved)

    def step(self, who, d, into, signing_in=False):
        """A step that has to work: sign-in, setup, or preparing one request."""
        label = f"{d.get('method', 'GET').upper()} {d['path']} as {who}"
        r = self.do(who, d, signing_in)
        if not 200 <= r.status < 400:
            raise NoAnswer(f"{label} answered {r.status}: {r.short()}")
        for name, how in (d.get("save") or {}).items():
            value = pick(r, how)
            if value is None:
                raise NoAnswer(f"{label}: found no {how!r} to save as {name}")
            into[name] = value


# ---------------------------------------------------------------- the spec

def as_list(x):
    return [] if x is None else x if isinstance(x, list) else [x]


def check_keys(d, allowed, where):
    if not isinstance(d, dict):
        raise Stop(f"{where} must be an object")
    extra = sorted(set(d) - allowed)
    if extra:
        raise Stop(f"{where}: unknown key {', '.join(map(repr, extra))}. Known: {', '.join(sorted(allowed))}")


def check_call(d, where, actors=None, default=None):
    if not isinstance(d.get("path"), str) or not d["path"].startswith("/"):
        raise Stop(f"{where}: path must start with /, with no host")
    if str(d.get("method", "GET")).upper() not in METHODS:
        raise Stop(f"{where}: method must be one of {', '.join(METHODS)}")
    if actors is not None and d.get("as", default) not in actors:
        raise Stop(f"{where}: 'as' must name an actor")


def is_write(r):
    return r.get("method", "GET").upper() != "GET" and not r.get("read_only")


def check_spec(s):
    check_keys(s, SPEC_KEYS, "spec")
    if not isinstance(s.get("actors"), dict) or not s["actors"] or not isinstance(s.get("requests"), list) or not s["requests"]:
        raise Stop("the spec needs actors and at least one request")
    for name, d in s["actors"].items():
        check_keys(d, ACTOR_KEYS, f"actor {name}")
        for step in as_list(d.get("login")):
            check_keys(step, STEP_KEYS - {"as"}, f"login of {name}")
            check_call(step, f"login of {name}")
    actors = {n: Actor(n, d) for n, d in s["actors"].items()}
    if all(a.signed_in for a in actors.values()):
        raise Stop('add an actor that is not signed in: "anonymous": {}')
    owned = [(m.lower() if isinstance(m, str) else "", a.name) for a in actors.values() for m in a.markers]
    for m, n in owned:
        if len(m.strip()) < 6 or re.search(r"[\"\\\n\t]", m):
            raise Stop(f"marker of {n}: use text of 6 or more characters, with no quotes, backslashes or line breaks")
        if any(m in m2 and n != n2 for m2, n2 in owned):
            raise Stop(f"marker of {n} also matches another actor's marker")
    for a in actors.values():
        sees = a.d.get("sees")
        a.sees = set(actors) if sees == "*" else set(as_list(sees)) | {a.name}
        if a.sees - set(actors):
            raise Stop(f"{a.name} sees unknown actor {', '.join(sorted(a.sees - set(actors)))}")
    for i, step in enumerate(as_list(s.get("setup")), 1):
        check_keys(step, STEP_KEYS, f"setup step {i}")
        check_call(step, f"setup step {i}", actors)
    names = set()
    for r in s["requests"]:
        check_keys(r, REQUEST_KEYS, "request")
        r["name"] = where = r.get("name") or f"{r.get('method', 'GET')} {r.get('path')}"
        if where in names:
            raise Stop(f"two requests are called {where!r}")
        names.add(where)
        check_call(r, where)
        for k in ("before", "after"):
            for step in as_list(r.get(k)):
                check_keys(step, STEP_KEYS, f"{where}: {k}")
                check_call(step, f"{where}: {k}", actors)
        owner, exp = r.get("owner"), r.get("expect")
        if owner is not None and owner not in actors:
            raise Stop(f"{where}: owner {owner!r} is not an actor")
        if not isinstance(exp, dict):
            raise Stop(f"{where}: expect must give an answer for each actor")
        unknown = sorted(set(exp) - set(actors) - {"others"})
        missing = [] if "others" in exp else sorted(set(actors) - set(exp))
        if unknown or missing:
            raise Stop(f"{where}: " + (f"unknown actor {', '.join(unknown)}" if unknown else f"no answer for {', '.join(missing)}; add one, or use \"others\""))
        r["expect"] = exp = {n: exp.get(n, exp.get("others")) for n in actors}
        wrong = [v for v in exp.values() if v not in ANSWERS]
        if wrong:
            raise Stop(f"{where}: {wrong[0]!r} is not one of {', '.join(ANSWERS)}")
        allowed = [n for n, v in exp.items() if v == "allow"]
        if not allowed and not r.get("nobody"):
            raise Stop(f"{where}: nobody is allowed, so a wrong path would pass too. Add an actor who is allowed, or \"nobody\": true if that is the rule")
        if set(as_list(r.get("may_show"))) - set(actors):
            raise Stop(f"{where}: may_show names an unknown actor")
        if "values" in r:
            if is_write(r) or not isinstance(r["values"], dict) or not all(isinstance(v, dict) and v for v in r["values"].values()):
                raise Stop(f'{where}: values is for reads, and looks like {{"alice": {{"total": 300}}}}')
        for k in ("contains", "values"):
            who = set(r[k]) if isinstance(r.get(k), dict) else set()
            if who - set(actors) - {"others"}:
                raise Stop(f"{where}: {k} names an unknown actor: {', '.join(sorted(who - set(actors) - {'others'}))}")
        if "values" in r:
            useless = sorted(n for n in r["values"] if exp.get(n) == "deny")
            if useless:
                raise Stop(f"{where}: {', '.join(useless)} is denied, so values can't be checked for them")
        sent = json.dumps([r["path"], r.get("body"), r.get("form"), r.get("headers")], ensure_ascii=False).lower()
        for m, n in owned:
            if m in sent:
                raise Stop(f"{where}: the request itself contains the marker of {n}, so an echo would look like their data")
        if "reset" in r and (not isinstance(r["reset"], str) or not r["reset"].strip()):
            raise Stop(f'{where}: reset is "restart" or a shell command')
        if is_write(r):
            v = r.get("verify")
            if not isinstance(v, dict):
                raise Stop(f"{where}: a write needs verify, a GET that shows whether anything changed")
            check_keys(v, {"as", "path", "headers", "ignore"}, f"{where}: verify")
            check_call(v, f"{where}: verify", actors, owner)
            if {"not-listed", "only-own"} & set(exp.values()):
                raise Stop(f"{where}: not-listed and only-own are for reads")
            if len(allowed) > 1 and r.get("method").upper() != "POST" and not r.get("before") and not r.get("reset") and "{actor}" not in json.dumps(r):
                raise Stop(f"{where}: {' and '.join(allowed)} would make the same change, so the second proves nothing. "
                           "Put {actor} in the body, or add before or reset so each actor starts fresh")
        else:
            if "not-listed" in exp.values() and not (owner and actors[owner].markers):
                raise Stop(f"{where}: not-listed needs an owner with a marker")
            for n in [n for n, v in exp.items() if v == "only-own"]:
                if not any(a.markers for a in actors.values() if a.name not in actors[n].sees):
                    raise Stop(f"{where}: only-own for {n} needs another actor with a marker, or nothing could be noticed")
            for n in allowed:
                can = {owner} if owner else actors[n].sees
                if per_actor(r.get("contains"), n) is None and not per_actor(r.get("values"), n) and not any(actors[x].markers for x in can):
                    raise Stop(f"{where}: nothing would prove {n} got the real answer. Give the owner a marker, or add contains or values")
    return actors


# ---------------------------------------------------------------- judging

def flat(x, at=""):
    if isinstance(x, dict) and x:
        return {k: v for key, val in x.items() for k, v in flat(val, f"{at}.{key}" if at else str(key)).items()}
    if isinstance(x, list) and x:
        return {k: v for i, val in enumerate(x) for k, v in flat(val, f"{at}[{i}]").items()}
    return {at or "(all)": x}


def changes(one, two, after, ignore):
    """What moved between two and after, leaving out what already moved between one and two."""
    if two.status != after.status:
        return [f"status {two.status} to {after.status}"]
    parsed = [r.json() for r in (one, two, after)]
    if all(isinstance(p, (dict, list)) for p in parsed):
        a, b, c = map(flat, parsed)
        gone = object()
        differs = lambda x, y: {k for k in {**x, **y} if x.get(k, gone) != y.get(k, gone)}
        names = lambda k: set(re.split(r"[.\[\]]+", k))
        return sorted(k for k in differs(b, c) - differs(a, b) if not names(k) & set(ignore))
    if one.text != two.text:
        raise NoAnswer("the verify page changes on every read; use one that returns JSON")
    return [] if two.text == after.text else ["page text"]


class Matrix:
    def __init__(self, spec, actors, client, reset):
        self.spec, self.actors, self.c, self.reset = spec, actors, client, reset
        self.cells, self.bad, self.unsure, self.missed, self.warn = {}, [], [], [], []
        self.seen, self.proved, self.spoiled = set(), set(), []

    def note_markers(self, reply):
        text = readable(reply)
        self.seen |= {a.name for a in self.actors.values() if holds(text, a.markers)}

    def leaks(self, r, who, reply):
        fine = self.actors[who].sees | set(as_list(r.get("may_show")))
        if r["expect"][who] == "allow" and r.get("owner"):
            fine = fine | {r["owner"]}
        if r["expect"][who] != "allow" and r.get("owner"):
            fine = fine - ({r["owner"]} - {who})
        text = readable(reply) + "\n" + "\n".join(v for _, v in reply.headers).lower()
        return [a.name for a in self.actors.values() if a.name not in fine and holds(text, a.markers)]

    def start_fresh(self, how):
        self.reset(how)
        self.spoiled.clear()
        self.c.prepare(self.spec)

    def cell(self, r, who):
        want, write = r["expect"][who], is_write(r)
        if r.get("reset"):
            self.start_fresh(r["reset"])
        for step in as_list(r.get("before")):
            self.c.step(step["as"], step, self.c.saved)
        try:
            if write:
                v, reader = r["verify"], r["verify"].get("as", r.get("owner"))
                one, two = self.c.do(reader, v), self.c.do(reader, v)
                if not two.ok:
                    raise NoAnswer(f"the verify read as {reader} answered {two.status} before the write")
                self.note_markers(two)
            reply = self.c.do(who, r)
            moved = None
            if write:
                end = time.monotonic() + (2 if want == "allow" and reply.status < 400 else 0)
                while True:
                    moved = changes(one, two, self.c.do(reader, v), as_list(v.get("ignore")))
                    if moved or time.monotonic() >= end:
                        break
                    time.sleep(0.1)
        finally:
            for step in as_list(r.get("after")):
                self.c.step(step["as"], step, self.c.saved)
        if reply.status == 429:
            raise NoAnswer("rate limited (429); turn the limit off for this run")
        self.spoils(r, who, reply, moved)
        return reply, self.judge(r, who, want, write, reply, moved)

    def spoils(self, r, who, reply, moved):
        """Remember a refused actor whose write seems to have worked: it can break the turns that follow."""
        if is_write(r) and r["expect"][who] == "deny" and (moved or reply.ok):
            self.spoiled.append((r, who))

    def knock_on(self, r):
        def things(x):
            return {p.split("?")[0].rstrip("/") for p in (x["path"], (x.get("verify") or {}).get("path")) if p}
        for past, who in reversed(self.spoiled):
            if past is r and (r.get("before") or r.get("reset")):
                continue
            if past is r or any(a == b or a.startswith(b + "/") or b.startswith(a + "/") for a in things(past) for b in things(r) if a and b):
                return f". This may be a knock-on effect: {who} should have been denied {past['name']}, but it seems to have gone through first. Fix that, or add before or reset, and run again"
        return ""

    def judge(self, r, who, want, write, reply, moved):
        s, owner = reply.status, r.get("owner")
        leaked = self.leaks(r, who, reply)
        shown = f"HOLE: the answer contains data of {', '.join(leaked)}" if leaked else ""
        if want == "deny":
            if moved:
                return f"HOLE: answered {s}, and the write went through ({', '.join(moved[:3])})"
            if shown:
                return shown
            if s in REFUSED:
                return None
            if 300 <= s < 400:
                return f"check this: redirected to {reply.header('location')} instead of 401, 403 or 404"
            texts = r.get("contains")
            for secret in texts.values() if isinstance(texts, dict) else as_list(texts):
                secret = str(fill(secret, {**self.c.saved, **self.actors[who].vars}, False))
                if reply.ok and secret in reply.text:
                    return f"HOLE: answered {s} with {secret!r}, which only allowed actors should get"
            if reply.ok:
                return f"check this: answered {s} instead of refusing" + (", though nothing changed" if write else "") + f". Body: {reply.short()}"
            return f"check this: {s} is not a refusal. The request may have failed before any access check. Body: {reply.short()}"
        if shown:
            return shown
        if want in ("not-listed", "only-own"):
            if not reply.ok:
                return f"check this: answered {s}. If refusing is right, the rule is deny"
            if not reply.text.strip():
                return f"check this: {s} with an empty body, so nothing was listed at all"
            return self.wrong_values(r, who, reply)
        if not (reply.ok or write and 300 <= s < 400):
            return f"should be allowed, but got {s}. Body: {reply.short()}"
        need = fill(per_actor(r.get("contains"), who), {**self.c.saved, **self.actors[who].vars}, True)
        if need is not None and str(need) not in reply.text:
            return f"answered {s}, but {need!r} is not in the body: {reply.short()}"
        if write:
            return None if moved else f"answered {s}, but the verify read shows no change"
        if per_actor(r.get("values"), who):
            return self.wrong_values(r, who, reply)
        if need is None:
            can = {owner} if owner else self.actors[who].sees
            if not any(holds(readable(reply), self.actors[n].markers) for n in can):
                return f"answered {s}, but without the data it should show: {reply.short()}"
        return None

    def wrong_values(self, r, who, reply):
        for where, want in (per_actor(r.get("values"), who) or {}).items():
            want = fill(want, {**self.c.saved, **self.actors[who].vars}, True)
            got = pick(reply, where)
            if got != want:
                return f"check this: {where} is {got!r}, not {want!r}. It may count data of others, or the expected value is wrong"
        return None

    def warn_numbers(self, r, who, reply):
        if per_actor(r.get("values"), who):
            return
        marked = any(holds(readable(reply), a.markers) for a in self.actors.values())
        found = bare_numbers(reply, marked)
        if found:
            self.warn.append((r["name"], who, f"{', '.join(found[:3])}{' and more' if len(found) > 3 else ''}: a number can mix in data of others without showing a marker. Give the right number in values"))

    def run(self):
        order = {"deny": 0, "not-listed": 1, "only-own": 1, "allow": 2}
        out = [a.name for a in self.actors.values() if not a.signed_in]
        for r in self.spec["requests"]:
            for who in sorted(self.actors, key=lambda n: (order[r["expect"][n]], n == r.get("owner"))):
                want = r["expect"][who]
                try:
                    reply, problem = self.cell(r, who)
                except NoAnswer as e:
                    self.cells[r["name"], who] = f"?{want} --"
                    self.missed.append((r["name"], who, str(e) + self.knock_on(r)))
                    continue
                self.cells[r["name"], who] = f"{'!' if problem else ' '}{want} {reply.status}"
                if problem and want != "deny" and not problem.startswith("HOLE"):
                    problem += self.knock_on(r)
                if problem:
                    self.bad.append((r["name"], who, f"expected {want}. {problem}"))
                elif want != "deny":
                    if not is_write(r):
                        self.warn_numbers(r, who, reply)
                    self.note_markers(reply)
                    if all(r["expect"][n] == "deny" for n in out):
                        self.proved.add(who)
            if r.get("reset") and r is not self.spec["requests"][-1]:
                try:
                    self.start_fresh(r["reset"])
                except NoAnswer:
                    pass                        # later cells will say what is broken
        for a in self.actors.values():
            if a.signed_in and a.name not in self.proved:
                self.unsure.append(f"{a.name}: sign-in not proved. No request that anonymous is denied worked for them, so their denials may only mean a broken sign-in")
            if a.markers and a.name not in self.seen:
                self.unsure.append(f"{a.name}: their marker never appeared, so \"no leak\" says nothing. Plant it in setup, or copy text from a row they already own, and read it back as {a.name}")

    def table(self):
        names = list(self.actors)
        rows = [["request"] + [" " + n for n in names]] + [[r["name"]] + [self.cells[r["name"], n] for n in names] for r in self.spec["requests"]]
        width = [max(len(row[i]) for row in rows) for i in range(len(names) + 1)]
        for row in rows:
            print("  ".join(c.ljust(w) for c, w in zip(row, width)).rstrip())


# ---------------------------------------------------------------- routes in the code

STR = r"""['"`]([^'"`\n]*)['"`]"""
PY_ROUTE = re.compile(r"^[ \t]*@([\w.]+)\.(route|get|post|put|patch|delete|api_route)\(\s*(?:path\s*=\s*|rule\s*=\s*)?[rf]?" + STR + r"([^\n]*(?:\n[^\n@]*?)??)\)[ \t]*(?:#.*)?$", re.M)
PY_GROUP = re.compile(r"^(\w+)\s*(?::[^=\n]+)?=\s*(?:\w+\.)?(?:Blueprint|APIRouter)\(([^)]*)\)", re.M)
PY_MOUNT = re.compile(r"\.(?:include_router|register_blueprint)\(\s*([\w.]+)([^)]*)\)")
PY_PREFIX = re.compile(r"\b(?:url_)?prefix\s*=\s*" + STR)
JS_TOKEN = re.compile(r"""(?P<gap>//[^\n]*|/\*.*?\*/)|(?P<text>'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`)"""
                      r"""|(?:(?<=[(,=:\[!&|?{};\n])|(?<=\breturn))[ \t]*(?P<rx>/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/[a-z]*)""", re.S)
JS_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE", "del": "DELETE", "all": "ANY"}
JS_MADE = re.compile(r"(?:(?<![\w$])([\w$]+)\s*(?::[^=;\n]+)?=\s*(?:await\s+)?)?(?<![\w$])(new\s+)?(?:\w+\.)?"
                     r"(express|Express|[Ff]astify|(?!use[A-Z]|create(?:Browser|Hash|Memory)|Browser|Hash|Memory)\w*Router|\w*Hono)\s*(?:<[^()]*?>)?\s*\(")
JS_HEAD = re.compile(r"(?<![\w$])([\w$]+)\s*(?=[?!]?\.\s*(?:get|post|put|patch|delete|del|all|on|use|route|register|prefix|openapi)\s*[<(])")
JS_LINK = re.compile(r"\s*[?!]?\.\s*(\w+)\s*(?:<[^()]*?>)?\s*\(")
JS_TYPED = re.compile(r"([\w$]+)\s*\??\s*:\s*(?:\w+\.)?(?:Express|Application|I?Router|FastifyInstance|\w*Hono|KoaRouter)\b")
JS_IMPORT = re.compile(r"""(?<![\w$.])(?:import\s+(?:type\s+)?([^'"`;()]+?)\s+from\s*|(?:const|let|var)\s+([\w$]+|\{[^}]*\})\s*(?::[^=\n]+)?=\s*(?:await\s+)?(?:require|import)\s*\(\s*)(['"][^'"\n]+['"])""")
JS_REEXPORT = re.compile(r"""\bexport\s*(\*|\{[^}]*\})\s*from\s*(['"][^'"\n]+['"])""")
JS_NAMED = re.compile(r"(?<![\w$.])(?:function\s*\*?\s*([\w$]+)|class\s+([\w$]+)|(?:const|let|var)\s+([\w$]+)\s*(?::[^=\n]+)?=\s*(?:async\s*)?(?:function\b|(?:<[^>]*>\s*)?\([^()]*\)\s*(?::[^={]+)?=>|[\w$]+\s*=>))")
RECEIVER = re.compile(r"(?i)^(app|server|api|fastify|instance|hono|\w*router|\w*routes|v\d+)$")
JS_FRAMEWORK = re.compile(r"(?i)\b(express|fastify|hono|koa)\b")


RAW = r"(?:url|pathname|path|\w+(?:Path|_path|Url|_url))"
RAW_JS = re.compile(r"\bcreateServer\(|\bIncomingMessage\b|\breq(?:uest)?\.url\b")
RAW_PY = re.compile(r"\bBaseHTTPRequestHandler\b|\bSimpleHTTPRequestHandler\b|def do_(?:GET|POST)\b")
RAW_SAME = re.compile(r"(?<!location\.)(?<!router\.)\b" + RAW + r"\s*={2,3}\s*" + STR)
RAW_FLIP = re.compile(STR + r"\s*={2,3}\s*(?:\w+\.)*" + RAW + r"\b")
RAW_IN = re.compile(r"\b" + RAW + r"\s+in\s*[\[({]([^\])}]*)[\])}]")
RAW_START = re.compile(r"\b" + RAW + r"\.starts[Ww]ith\(\s*" + STR)
RAW_CASE = re.compile(r"\bcase\s+" + STR + r"\s*:")
RAW_KEY = re.compile(r"['\"`](GET|POST|PUT|PATCH|DELETE) (/[^'\"`\s]*)['\"`]")
RAW_JS_RE = re.compile(r"(?<![\w)*/])/(\^?\\/(?:\\.|\[(?:\\.|[^\]\n])*\]|[^/\n\[\\])*)/[a-z]*")
RAW_PY_RE = re.compile(r"\bre\.(?:match|fullmatch|search|compile)\(\s*r?['\"](\^?/[^'\"\n]*)['\"]")
RAW_VERB = re.compile(r"(?i)\b(?:\w*method|command|verb)\s*[!=]==?\s*['\"`](GET|POST|PUT|PATCH|DELETE)['\"`]")


def regex_path(src):
    """Turn a simple route pattern such as ^\\/orders\\/(\\d+)$ into /orders/:id. None if it is not simple."""
    s = re.sub(r"\[(?:\\.|[^\]])*\]|\\[dwDWsS]|(?<!\\)\.", "\0", src).lstrip("^")
    s = re.sub(r"(?<!\\)\$", "", s)

    def group(m):
        if m.group(2) in ("?", "*"):
            return ""
        return "\0" if re.search("[\0|]", m.group(1)) else m.group(1)
    for _ in range(4):
        s = re.sub(r"(?<!\\)\((?:\?(?:P?<\w+>|:))?([^()]*)\)([?*+]|\{[\d,]+\})?", group, s)
    s = re.sub(r"\0(?:[*+?]|\{[\d,]+\})*", "\0", s)
    s = re.sub(r"\\(\W)", r"\1", re.sub(r"\\?/\?", "", s))
    if not s.startswith("/") or re.search(r"[()|\\^*+?{}]", s):
        return None
    return "/".join(":id" if "\0" in seg else seg for seg in s.split("/"))


def raw_routes(text, python):
    """Routes of an app with no framework, from comparisons with the request path. ANY when the method isn't clear."""
    hits = [(m.start(), m.end(), m.group(1)) for rx in (RAW_SAME, RAW_FLIP) for m in rx.finditer(text)]
    hits += [(m.start(), m.end(), p) for m in RAW_IN.finditer(text) for p in re.findall(STR, m.group(1))]
    hits += [(m.start(), m.end(), m.group(1).rstrip("/") + "/*") for m in RAW_START.finditer(text)]
    if re.search(r"\bswitch\s*\((?:\w+\.)*" + RAW + r"\)", text):
        hits += [(m.start(), m.end(), m.group(1)) for m in RAW_CASE.finditer(text)]
    hits += [(m.start(), m.end(), regex_path(m.group(1)) or "") for m in (RAW_PY_RE if python else RAW_JS_RE).finditer(text)]
    hits = sorted(h for h in hits if h[2].startswith("/") and h[2] not in ("/*", "//"))
    lines = text.splitlines()
    out = [(v, p) for v, p in RAW_KEY.findall(text)]
    for i, (a, b, path) in enumerate(hits):
        start, end = text.rfind("\n", 0, a) + 1, text.find("\n", b)
        line = text[start:end if end >= 0 else len(text)]
        after = hits[i + 1][0] if i + 1 < len(hits) else len(text)
        alone = sum(start <= h[0] < start + len(line) for h in hits) == 1
        verbs = RAW_VERB.findall(line) if alone else []
        name = re.search(r"(\w+)\s*=\s*[^=;{}]*$", text[start:a])
        if not verbs and name:
            verbs = [v for x in lines if re.search(r"\b" + re.escape(name.group(1)) + r"\b", x) for v in RAW_VERB.findall(x)]
        if not verbs and python:
            defs = re.findall(r"^[ \t]*(?:async\s+)?def\s+(\w+)", text[:a], re.M)
            verbs = [defs[-1][3:]] if defs and defs[-1][:3] == "do_" and defs[-1][3:] in METHODS else []
        if not verbs:
            indent, block = len(line) - len(line.lstrip()), []
            for x in text[start + len(line) + 1:max(after, start)].splitlines():
                if x.strip() and len(x) - len(x.lstrip()) <= indent:
                    break
                block.append(x)
            verbs = RAW_VERB.findall("\n".join(block))
        out += [(v.upper(), path) for v in verbs or ["ANY"]]
    return out


def norm(path):
    out = []
    for seg in path.split("?")[0].split("/"):
        if not seg:
            continue
        if seg.startswith("[...") or seg.startswith("[[...") or re.match(r"[{<](path:|.*:path\})", seg) or seg.startswith("*"):
            out.append("**")
        elif re.search(r"[{<]|^:|^\[", seg):
            out.append("*")
        else:
            out.append(seg)
    return out


def files_in(root):
    for d, dirs, names in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in LINKED | SKIPPED | {"dist", "build", "coverage", "site-packages", "tests", "test", "__tests__", "e2e"} and not x.startswith("."))
        for n in sorted(names):
            if re.search(r"\.(py|[cm]?[jt]sx?)$", n) and not re.search(r"^test_|_test\.py$|\.(test|spec|d)\.|^conftest", n):
                p = Path(d) / n
                if p.stat().st_size < 1_000_000:
                    yield p, p.read_text("utf-8", "replace")


class JsFile:
    """One file, with comments blanked, and a copy with string contents blanked so brackets can be counted."""

    def __init__(self, path, text):
        blank = lambda s: re.sub(r"[^\n]", " ", s)
        self.path = path
        self.code = JS_TOKEN.sub(lambda m: blank(m.group()) if m.group("gap") else m.group(), text)
        self.bones = JS_TOKEN.sub(lambda m: blank(m.group()) if m.group("gap") else re.sub(r"[^\n]", '"', m.group()), text)
        self.made, self.apps, self.prefix, self.names, self.spans = set(), set(), {}, {}, []
        self.consts = dict(re.findall(r"(?:const|let|var)\s+([\w$]+)\s*(?::[^=\n]+)?=\s*(['\"`][^'\"`\n]*['\"`])", self.code))
        self.typed = set(JS_TYPED.findall(self.bones))
        for a, b, src in JS_IMPORT.findall(self.code):
            self.add_names(a or b, src[1:-1])
        self.named = {}
        for m in JS_NAMED.finditer(self.bones):
            at = self.bones.find("{", m.end() - 1 if m.group(3) else m.end())
            if m.group(1):                      # step over the parameters, which may hold braces
                at = self.bones.find("{", self.close(self.bones.find("(", m.end())))
            if at >= 0:
                self.named[m.group(1) or m.group(2) or m.group(3)] = (at, self.close(at))

    def add_names(self, what, src):
        inner = re.search(r"\{([^}]*)\}", what)
        for part in inner.group(1).split(",") if inner else []:
            w = re.findall(r"[\w$]+", re.sub(r"^\s*type\s", "", part))
            if w:
                self.names[w[-1]] = (src, None if w[0] == "default" else w[0])
        first = re.match(r"\s*(?:\*\s*as\s+)?([\w$]+)", what)
        if first:
            self.names[first.group(1)] = (src, None)

    def close(self, at):
        """Position just after the bracket that closes the one at `at`."""
        depth = 0
        for m in re.compile(r"[(\[{}\])]").finditer(self.bones, max(at, 0)):
            depth += 1 if m.group() in "([{" else -1
            if depth <= 0:
                return m.end()
        return len(self.bones)

    def args(self, at):
        """The arguments of the call whose ( is at `at`, as (start, text), and where the call ends."""
        end, out, i, start = self.close(at), [], at + 1, at + 1
        while i < end - 1:
            if self.bones[i] in "([{":
                i = self.close(i)
                continue
            if self.bones[i] == ",":
                out.append((start, self.code[start:i]))
                start = i + 1
            i += 1
        out.append((start, self.code[start:max(start, end - 1)]))
        return [(a + len(t) - len(t.lstrip()), t.strip()) for a, t in out if t.strip()], end

    def chain(self, at):
        """Calls written one after another: .route("/x").get(a).post(b), on one line or many."""
        while True:
            m = JS_LINK.match(self.bones, at)
            if not m:
                return
            found, end = self.args(m.end() - 1)
            yield m.group(1), found, m.start()
            at = end

    def paths(self, text):
        """The strings an argument stands for. A part that can't be worked out gives None."""
        text = re.sub(r"\s+as\s+const$", "", text)
        if text[:1] == "[" and text[-1:] == "]":
            return [p for t in re.findall(r"'[^']*'|\"[^\"]*\"|`[^`]*`|[\w$]+", text) for p in self.paths(t)]
        text = self.consts.get(text, text)
        if not re.fullmatch(r"'[^'\n]*'|\"[^\"\n]*\"|`[^`\n]*`", text):
            return [None]
        out = text[1:-1]
        if text[0] == "`":
            for name in re.findall(r"\$\{\s*([\w$]+)\s*\}", out):
                if name in self.consts:
                    out = re.sub(r"\$\{\s*" + re.escape(name) + r"\s*\}", lambda _: self.consts[name][1:-1], out)
        return [None if "${" in out else out]


def js_routes(root, texts):
    """Express, Fastify, Hono and Koa routes. A router is a (file, name) pair; mounts link it to its parent."""
    files = {p: JsFile(p, t) for p, t in texts.items()}
    bare = {}
    for p in files:
        bare.setdefault(p.with_suffix(""), p)
    mounts, calls, lost = {}, [], "(path not a plain string)"

    def locate(p, src):
        if src.startswith("."):
            bases = [Path(os.path.normpath(p.parent / src))]
        elif re.match(r"(@|~|#|src)/", src):
            tail = Path(re.sub(r"^(@|~|#|src)/", "", src))
            bases = [root / "src" / tail, root / tail]
            same = {q.parents[len(tail.parts) - 1] / tail for q in bare if len(q.parts) > len(tail.parts)
                    and re.sub(r"\.[cm]?[jt]sx?$", "", str(tail)) in ("/".join(q.parts[-len(tail.parts):]), "/".join(q.parts[-len(tail.parts) - 1:-1]) if q.name == "index" else None)}
            bases += sorted(same) if len(same) == 1 else []
        else:
            return None
        for b in bases:
            plain = Path(re.sub(r"\.[cm]?[jt]sx?$", "", str(b)))
            for q in (b, plain, plain / "index", b / "index"):
                if q in files or q in bare:
                    return q if q in files else bare[q]
        return None

    def follow(q, name, depth=0):
        """Find where an imported name is really defined, through index files that only re-export."""
        f = files[q]
        if name and (name in f.made or name in f.named) or depth > 5:
            return q, name
        for what, src in JS_REEXPORT.findall(f.code):
            to = locate(q, src[1:-1])
            if not to:
                continue
            if what == "*":
                end = follow(to, name, depth + 1)
                if name and (end[1] in files[end[0]].made or end[1] in files[end[0]].named):
                    return end
            for part in what.strip("{}").split(","):
                w = re.findall(r"[\w$]+", part)
                if w and w[-1] == (name or "default"):
                    return follow(to, None if w[0] == "default" else w[0], depth + 1)
        if name in f.names:
            src, inner = f.names[name]
            to = locate(q, src)
            if to:
                return follow(to, inner, depth + 1)
        return q, None

    def node(f, name, at):
        """The router a name means at this place in the file."""
        if name in f.made:
            return f.path, name
        return inside(f, at) or (f.path, None)

    def inside(f, at):
        around = [(b - a, key) for a, b, key in f.spans if a <= at < b]
        around += [(b - a, key) for key, (a, b) in f.named.items() if a <= at < b and (f.path, key) in mounts]
        return (f.path, min(around, key=lambda x: x[0])[1]) if around else None

    def targets(f, start, text):
        """The routers passed to use, route or register."""
        m = re.match(r"(?:await\s+)?(?:require|import)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)(?:\.(?!default\b)(\w+))?", text)
        if m:
            q = locate(f.path, m.group(1))
            return [follow(q, m.group(2))] if q else []
        if re.match(r"(?:async\s*)?(?:function\b|\(|[\w$]+\s*=>)", text):
            f.spans.append((start, start + len(text), start))
            return [(f.path, start)]
        m = re.match(r"(?:await\s+)?(?:new\s+)?([\w$]+)(?:\.([\w$]+))?", text)
        if not m:
            return []
        name, member = m.groups()
        if name in f.made or name in f.named:
            return [(f.path, name)]
        if name not in f.names:
            return []
        src, inner = f.names[name]
        q = locate(f.path, src)
        if not q:
            return []
        if inner is None and member and (member in files[q].made or member in files[q].named):
            inner = member
        return [follow(q, inner)]

    for f in files.values():
        if not JS_FRAMEWORK.search(f.code) and not re.search(r"\.(get|post|put|patch|delete|route|use|register)\s*[<(]", f.bones):
            continue
        starts = []
        for m in JS_MADE.finditer(f.bones):
            if not m.group(2) and m.group(3) in ("Express", "Hono"):
                continue
            opts, end = f.args(m.end() - 1)
            if m.group(1):
                f.made.add(m.group(1))
                own = re.search(r"\bprefix\s*:\s*(['\"`][^'\"`]*['\"`]|[\w$]+)", " ".join(t for _, t in opts))
                if own:
                    f.prefix[m.group(1)] = f.paths(own.group(1))[0]
            starts.append((m.group(1), end, m.start(), m.group(3)))
        f.apps = {n for n, _, _, kind in starts if n and re.fullmatch(r"(?i)express|fastify", kind)}
        for m in JS_HEAD.finditer(f.bones):
            starts.append((m.group(1), m.end(), m.start(), None))
        for name, at, begin, kind in starts:
            sure = bool(kind) or name in f.made or name in f.typed
            if not sure and not (RECEIVER.match(name or "") and (name.lower() != "api" or JS_FRAMEWORK.search(f.code))):
                continue
            here = None
            for verb, args, pos in f.chain(at):
                first = args[0][1] if args else ""
                if verb == "basePath" and args and name:
                    f.prefix[name] = f.paths(first)[0]
                elif verb == "prefix" and args and name:
                    f.prefix[name] = f.paths(first)[0]
                elif verb in ("use", "route", "register", "mount") and len(args) > (verb != "use" and verb != "register") and not first.startswith("{"):
                    calls.append(("mount", f, name, begin, verb, args))
                elif verb == "route" and first.startswith("{"):
                    calls.append(("object", f, name, begin, first, sure))
                elif verb == "openapi" and args:
                    m = re.search(r"\b" + re.escape(first) + r"\s*=\s*createRoute\s*\(", f.bones) if re.fullmatch(r"[\w$]+", first) else None
                    calls.append(("object", f, name, begin, f.args(m.end() - 1)[0][0][1] if m else first, sure))
                elif verb == "route" and args:
                    here = f.paths(first)
                elif verb == "on" and len(args) > 2:
                    for v in f.paths(first):
                        if v and v.upper() in METHODS:
                            calls.append(("route", f, name, begin, v.upper(), f.paths(args[1][1])))
                elif verb in JS_VERBS and here is not None:
                    calls.append(("route", f, name, begin, JS_VERBS[verb], here))
                elif verb in JS_VERBS and len(args) > 1:
                    got = f.paths(first)
                    if got[0] is not None and not got[0].startswith("/") and len(args) > 2:
                        got = f.paths(args[1][1])                       # koa: get("name", "/path", handler)
                    if sure or any(x and x.startswith("/") for x in got):
                        calls.append(("route", f, name, begin, JS_VERBS[verb], got))

    for kind, f, name, at, verb, args in [c for c in calls if c[0] == "mount"]:
        if verb == "register":
            opts = args[1][1] if len(args) > 1 else ""
            m = re.search(r"\bprefix\s*:\s*(['\"`][^'\"`]*['\"`]|[\w$]+)", opts)
            pre = f.paths(m.group(1)) if m else [""]
            folder = re.search(r"\bdir\s*:\s*(.*)", opts, re.S)
            if folder and re.match(r"(?i)\w*autoload", args[0][1]):
                base = Path(os.path.normpath(f.path.parent.joinpath(*[s.strip("/") for s in re.findall(r"['\"`]([^'\"`]*)['\"`]", folder.group(1).split("options")[0])])))
                for q in files:
                    if base != f.path.parent and base in q.parents:
                        sub = "/".join(re.sub(r"^_", ":", s) for s in q.parent.relative_to(base).parts)
                        mounts.setdefault((q, None), []).append((f, name, at, [None if x is None else x.rstrip("/") + "/" + sub for x in pre]))
                continue
            what = args[:1]
        else:
            pre, what = f.paths(args[0][1]), args[1:]
            if pre == [None] and (verb == "use" and (len(args) == 1 or targets(f, *args[0]))):
                pre, what = [""], args
            elif len(args) == 1:
                continue
        for start, text in what:
            for t in targets(f, start, text):
                mounts.setdefault(t, []).append((f, name, at, pre))

    # A Hono app looks the same as a Hono router, so the one that mounts the others counts as the app.
    top = {node(g, parent, at) for ups in mounts.values() for g, parent, at, _ in ups}
    for f in files.values():
        f.apps |= {n for n in f.made if (f.path, n) in top and (f.path, n) not in mounts and re.search(re.escape(n) + r"\b[^=;\n]*=\s*new\s+\w*Hono\b", f.bones)}

    def prefixes(n, trail=()):
        """Every (prefix, certain) a router can be reached under."""
        path, name = n
        f = files[path]
        own = f.prefix.get(name, "") if isinstance(name, str) else ""
        up = mounts.get(n)
        if not up and name in f.made:
            at = re.search(r"(?<![\w$])" + re.escape(name) + r"\s*(?::[^=;\n]+)?=", f.bones)
            around = inside(f, at.start()) if at else None
            up = mounts.get(around) if around else None
        if not up and name not in f.apps:
            up = mounts.get((path, None))
        if not up or n in trail or len(trail) > 6:
            return [(own or "", own is not None and name in f.apps)]
        out = set()
        for g, parent, at, pre in up:
            for above, sure in prefixes(node(g, parent, at), trail + (n,)):
                for x in pre:
                    # The top of the tree is certain once something is mounted on it.
                    out.add((join(above, x or "", own or ""), x is not None and own is not None and (sure or not mounts.get(node(g, parent, at)))))
        return sorted(out)

    def join(*parts):
        return "/" + "/".join(x.strip("/") for x in parts if x.strip("/"))

    found = []
    for kind, f, name, at, a, b in calls:
        if kind == "mount":
            continue
        if kind == "object":
            m = re.search(r"\bmethod\s*:\s*(\[[^\]]*\]|['\"`]\w+['\"`])", a)
            u = re.search(r"\b(?:url|path)\s*:\s*(['\"`][^'\"`]*['\"`]|[\w$]+)", a)
            if not m or not u:
                continue
            verbs, paths = [v.upper() for v in re.findall(r"\w+", m.group(1)) if v.upper() in METHODS], f.paths(u.group(1))
        else:
            verbs, paths = [a], b
        for pre, sure in prefixes(node(f, name, at)):
            for x in paths:
                full = lost if x is None else join(pre, x)
                found += [(v, full, f.path.relative_to(root).as_posix(), sure and x is not None) for v in verbs]
    return found


def find_routes(root):
    """Simple text matching. Returns (method, path, file, certain of the full path?)."""
    files = dict(files_in(root))
    stems = {}
    for p in files:
        stems.setdefault(p.parent.name if p.stem in ("index", "__init__") else p.stem, []).append(p)
    found, mounts = [], {}                       # mounts: file -> [(mounting file, prefix)]
    for p, text in files.items():
        if p.suffix == ".py":
            for target, rest in PY_MOUNT.findall(text):
                prefix = PY_PREFIX.search(rest)
                head, _, _ = target.rpartition(".")
                stem = head.split(".")[-1]
                if not stem:
                    m = re.search(r"from\s+([\w.]+)\s+import\s+[^\n]*\b" + re.escape(target) + r"\b", text)
                    stem = m.group(1).strip(".").split(".")[-1] if m else None
                if stem and len(stems.get(stem, [])) == 1:
                    mounts.setdefault(stems[stem][0], []).append((p, prefix.group(1) if prefix else ""))

    def prefixes(p, depth=0):
        if p not in mounts or depth > 4:
            return [""]
        return sorted({up.rstrip("/") + "/" + pre.strip("/") if pre.strip("/") else up for q, pre in mounts[p] for up in prefixes(q, depth + 1)})

    def add(p, method, path, known):
        for pre in prefixes(p):
            full = "/" + "/".join(x for x in (pre.strip("/"), path.strip("/")) if x)
            found.append((method.upper(), full, str(p.relative_to(root)), known or p in mounts))

    for p, text in files.items():
        rel = p.relative_to(root).as_posix()
        if p.suffix == ".py":
            groups = {n: (PY_PREFIX.search(args) or [None, ""])[1] for n, args in PY_GROUP.findall(text)}
            for obj, verb, path, rest in PY_ROUTE.findall(text):
                m = re.search(r"methods\s*=\s*[\[({]([^\])}]*)", rest)
                verbs = re.findall(r"\w+", m.group(1)) if m else ["GET"] if verb in ("route", "api_route") else [verb]
                for v in verbs:
                    if v.upper() in METHODS:
                        add(p, v, groups.get(obj, "").rstrip("/") + "/" + path.strip("/"), obj not in groups or bool(groups[obj]))
            if RAW_PY.search(text):
                found += [(v, path, rel, True) for v, path in raw_routes(text, True)]
            continue
        nxt = re.search(r"(?:^|/)app/((?:.*/)?)route\.[cm]?[jt]sx?$", rel)
        api = re.search(r"(?:^|/)pages/(api/.*)\.[cm]?[jt]sx?$", rel)
        if nxt:
            path = "/" + "/".join(s for s in nxt.group(1).split("/") if s and not re.match(r"\(.*\)$|@", s))
            verbs = set(re.findall(r"export\s+(?:async\s+)?(?:function|const|let)\s+(GET|POST|PUT|PATCH|DELETE)\b", text))
            for g in re.findall(r"export\s*(?:const\s*)?\{([^}]*)\}", text):
                verbs |= set(re.findall(r"\b(GET|POST|PUT|PATCH|DELETE)\b", g))
            found += [(v, path, rel, True) for v in sorted(verbs)]
        elif api:
            found.append(("ANY", "/" + re.sub(r"/index$", "", api.group(1)), rel, True))
        else:
            if RAW_JS.search(text):
                found += [(v, path, rel, True) for v, path in raw_routes(JsFile(p, text).code, False)]
    found += js_routes(root, {p: t for p, t in files.items() if p.suffix != ".py"})
    return list(dict.fromkeys(found))


def fits(route, segs, sure):
    if "**" in route:
        i = route.index("**")
        return len(segs) >= i and all(a in ("*", b) for a, b in zip(route[:i], segs))
    if len(route) == len(segs):
        return all(a in ("*", b) for a, b in zip(route, segs))
    return not sure and len(segs) > len(route) and any(s != "*" for s in route) and all(a in ("*", b) for a, b in zip(route, segs[-len(route):]))


def uncovered(routes, spec):
    norms = [(m, norm(p), sure) for m, p, _, sure in routes]
    covered = set()
    for r in spec["requests"]:
        # {id} stands for a real value here, so it must land on a parameter and not on a fixed word
        segs = ["{}" if SLOT.search(s) else s for s in r["path"].split("?")[0].split("/") if s]
        hits = [(sum(s not in ("*", "**") for s in n), i) for i, (m, n, sure) in enumerate(norms)
                if m in ("ANY", r.get("method", "GET").upper()) and fits(n, segs, sure)]
        covered |= {i for score, i in hits if score == max(hits)[0]}
    skip = spec.get("skip_routes") or {}
    left, skipped = [], []
    for i, (m, p, f, sure) in enumerate(routes):
        if i not in covered:
            why = next((w for k, w in skip.items() if k.split(" ", 1)[0].upper() == m and norm(k.split(" ", 1)[-1]) == norms[i][1]), None)
            (skipped if why else left).append(f"{m:<6} {p}  {f}" + (f"  ({why})" if why else "" if sure else "  (mounted elsewhere, so the start of the path is unknown)"))
    return left, skipped


# ---------------------------------------------------------------- running

def guard_sockets(blocked):
    """An adapter runs in this process, so hold it to the same rule as base."""
    def hook(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple):
            host = str(args[1][0])
            if args[0].type & 0xF == socket.SOCK_STREAM and not (host in ("", "localhost", "0.0.0.0") or loopback(host)):
                blocked.append(host)
                raise PermissionError(f"access-check: connection to {host} refused, only this machine is allowed")
    sys.addaudithook(hook)


def tail(log):
    try:
        lines = Path(log).read_text("utf-8", "replace").strip().splitlines()[-8:]
    except OSError:
        return ""
    return "\n" + "\n".join("    " + x for x in lines) if lines else ""


def open_port(ips, port):
    for ip in ips:
        try:
            socket.create_connection((ip, port), timeout=2).close()
            return True
        except OSError:
            pass
    return False


class App:
    """The app under test, when this script starts it."""

    def __init__(self, command, safe, copy_to, env, log, ready, wait, busy):
        self.command, self.safe, self.copy_to, self.log = command, safe, copy_to, log
        self.ready, self.wait, self.proc = ready, wait, None
        self.busy, self.folder = busy, copy_to or Path(safe.root)
        if copy_to:
            self.files = safe.survey()
            safe.check_size([(self.files, 1)])
        safe.given = {**env, **safe.given}  # set by the spec, so not missing
        self.env = {**safe.env(self.folder), "PYTHONUNBUFFERED": "1", **env}  # or a stopped app loses its last messages

    def start(self):
        """A restart gets a fresh copy too, so a database file inside the project goes back as well."""
        if self.copy_to:
            shutil.rmtree(self.copy_to, ignore_errors=True)
            self.safe.copy(self.copy_to, self.files)
        if self.command:
            # A stopped app can hold its port for a moment, and would then be taken for the new one.
            end = time.monotonic() + 10
            while self.busy():
                if time.monotonic() > end:
                    raise Stop("something still answers on the app's port after the app was stopped")
                time.sleep(0.05)
            with open(self.log, "ab") as out:
                self.proc = Safety.start(self.safe.rewrite(self.command, self.folder), self.folder, self.env, stdout=out, stderr=subprocess.STDOUT)
        self.wait_ready()

    def wait_ready(self):
        end = time.monotonic() + self.wait
        while True:
            if self.died():
                raise Stop(f"the app exited with code {self.proc.returncode}" + tail(self.log))
            last = self.ready()
            if not last:
                return
            if time.monotonic() > end or not self.command:
                raise Stop(f"the app is not ready: {last}" + tail(self.log))
            time.sleep(0.1)

    def died(self):
        return bool(self.proc and self.proc.poll())

    def stop(self):
        if self.proc:
            Safety.stop(self.proc)
            self.proc = None


def shell(command, safe, folder, env, limit=120):
    code, out, _ = safe.run(safe.rewrite(command, folder), folder, env, limit)
    if code is None:
        raise NoAnswer(f"the reset command took over {limit}s")
    if code:
        raise NoAnswer(f"the reset command exited with code {code}: {' '.join(out.split())[-200:]}")


def cannot(message):
    raise Stop(message)


def load(path, blocked):
    """Read a JSON spec, or import a Python one from inside the project copy."""
    if path.suffix != ".py":
        try:
            return json.loads(path.read_text("utf-8")), None, None
        except (OSError, ValueError) as e:
            raise Stop(f"could not read {path}: {e}")
    guard_sockets(blocked)
    try:
        m = importlib.util.spec_from_file_location("access_spec", str(path))
        mod = importlib.util.module_from_spec(m)
        m.loader.exec_module(mod)
        return mod.SPEC, getattr(mod, "request", None), getattr(mod, "reset", None)
    except (Exception, SystemExit) as e:
        raise Stop(f"could not load {path.name}: {type(e).__name__}: {e}")


def run(a):
    path = Path(a.spec).resolve()
    if not path.is_file():
        raise Stop(f"no such file: {a.spec}")
    here, python = Path.cwd(), path.suffix == ".py"
    safe = Safety(here, a, cannot)
    global SHELL
    SHELL = dict(os.environ)
    with safe.temp("access-check-") as tmp:
        try:
            return check(a, path, here, python, safe, tmp)
        finally:
            os.chdir(str(here))


def check(a, path, here, python, safe, tmp):
    app, log, blocked = None, tmp / "app.log", []
    try:
        if python:
            source = path.read_text("utf-8", "replace")
            own = {k for k in re.findall(r"^os\.environ\[['\"](\w+)['\"]\]\s*=", source, re.M)}
            bad = [b for b in remote_databases(here, {}) if b.split(" ")[0] not in own]
            if bad:
                raise Stop("this run changes data, and " + "; ".join(bad) + ". Set a local test database with os.environ at the top of the spec")
            files = safe.survey()
            safe.check_size([(files, 1)])
            safe.copy(tmp / "app", files)
            clean = safe.env(tmp / "app")
            os.environ.clear()  # the spec and the app run in this process
            os.environ.update(clean)
            root = tmp / "app"
            os.chdir(str(root))
            sys.path[:0] = [str(root), str(root / "src")]
        spec, adapter, reset_fn = load(path, blocked)
        if python:
            bad = remote_databases(here, {k: os.environ[k] for k in own if k in os.environ})
            if bad:
                raise Stop("this run changes data, and " + "; ".join(bad))
        actors = check_spec(spec)
        if bool(adapter) == bool(spec.get("base")):
            raise Stop("give either base, the app's local address, or a request() function in a Python spec")
        real = (here / spec.get("root", ".")).resolve()
        if not real.is_dir():
            raise Stop(f"root is not a folder: {real}")
        resets = {r["reset"] for r in spec["requests"] if r.get("reset")}
        if "restart" in resets and not (reset_fn if adapter else spec.get("start")):
            raise Stop("reset: restart needs " + ("a reset() function in the spec" if adapter else "start"))
        env = {str(k): str(v) for k, v in (spec.get("env") or {}).items()}
        if adapter:
            if env or spec.get("start") or spec.get("root"):
                raise Stop("env, start and root do nothing with request(); set os.environ at the top of the spec, before importing the app")
            send, how = adapter_sender(adapter), "in process, on a copy of the project"
        else:
            base = spec["base"]
            command = spec.get("start")
            if "{port}" in base:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", 0))
                    port = str(s.getsockname()[1])
                if not command:
                    raise Stop("{port} needs start")
                base, command = base.replace("{port}", port), command.replace("{port}", port)
                env = {k: v.replace("{port}", port) for k, v in env.items()}
            scheme, host, port = parse_base(base)
            ips = addresses(host)
            bad = remote_databases(real, env)
            if bad:
                raise Stop("this run changes data, and " + "; ".join(bad) + ". Point it at a local test database with env in the spec")
            send, how = http_sender(scheme, host, port, ips, a.timeout), f"at {base}"
            if command:
                if open_port(ips, port):
                    raise Stop(f"port {port} is already in use, so the wrong app might answer. Stop it, or use {{port}} in base and start")
                how += ", started from " + ("the project folder" if spec.get("in_place") else "a copy of the project")
            else:
                how += ", already running"

            if str(real) != safe.root:
                safe = Safety(real, a, cannot)

            def ready():
                try:
                    r = send("GET", spec.get("ready", "/"), {}, None)
                except NoAnswer as e:
                    return str(e)
                fine = r.status < 500 and ("ready" not in spec or r.status < 400)
                return None if fine else f"GET {spec.get('ready', '/')} answers {r.status}"
            app = App(command, safe, tmp / "server" if command and not spec.get("in_place") else None, env, log, ready, float(spec.get("wait", 60)),
                      lambda: open_port(ips, port))
            app.start()

        def reset(kind):
            try:
                if kind != "restart":
                    shell(kind, safe, app.folder if app else Path.cwd(), app.env if app else dict(os.environ))
                elif adapter:
                    reset_fn()
                else:
                    app.stop()
                    app.start()
            except NoAnswer:
                raise
            except Exception as e:
                raise NoAnswer(f"reset failed: {e}")
        client = Client(send, actors)
        try:
            client.prepare(spec)
        except NoAnswer as e:
            raise Stop(f"sign-in or setup failed: {e}" + tail(log))
        m = Matrix(spec, actors, client, reset)
        m.run()
        if blocked:
            m.unsure.append(f"the app tried to reach {', '.join(sorted(set(blocked)))}, which was refused")
        if app and app.died():
            m.unsure.append(f"the app exited with code {app.proc.returncode} during the run" + tail(log))
        said = log.read_text("utf-8", "replace") if log.is_file() else ""
        lost = safe.missing(said, *(" ".join(map(str, x)) for x in m.bad + m.missed))
        if lost:
            m.unsure.append(f"the app names {', '.join(lost)}, which was left out, so its answers may be wrong for that reason. Pass a test value: --env {lost[0]}=test")
        code = report(m, spec, how, real)
        return 2 if lost else code
    finally:
        if app:
            app.stop()


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "es" if word.endswith("ch") else "s")


def grouped(title, items):
    """One entry per request, and one line per different problem in it."""
    if not items:
        return
    print(f"\n{title}")
    requests = {}
    for name, who, text in items:
        requests.setdefault(name, {}).setdefault(text, []).append(who)
    for i, (name, problems) in enumerate(requests.items(), 1):
        print(f"{i}. {name}")
        for text, people in problems.items():
            print(f"   {', '.join(sorted(people))}: {text}")


def report(m, spec, how, root):
    print(f"App {how}\n")
    m.table()
    print("\nEach cell: expected answer, then the real status. ! mismatch, ? could not check.")
    grouped("MISMATCHES", m.bad)
    grouped("COULD NOT CHECK", m.missed)
    if m.unsure:
        print("\nNOT PROVED")
        for x in m.unsure:
            print(f"- {x}")
    grouped("CHECK THESE NUMBERS", m.warn)
    notes = [f"{a.name} has no marker, so leaks of their data are not looked for" for a in m.actors.values() if a.signed_in and not a.markers and a.sees == {a.name}]
    notes += [f"{r['name']}: nobody is allowed, so a wrong path would look the same. Check it by hand" for r in spec["requests"] if "allow" not in r["expect"].values()]
    for n in notes:
        print(f"note: {n}")
    routes = find_routes(root)
    left, skipped = uncovered(routes, spec)
    if routes:
        print(f"\nROUTES (approximate, from text matching): {len(routes)} found, {len(routes) - len(left) - len(skipped)} in the spec, {len(skipped)} skipped on purpose, {len(left)} not covered")
        coverage = plural(len(left), "route") + " without a rule"
    else:
        print("\nROUTES: coverage unknown. No routes were recognised in the code, so list them by hand and compare.")
        coverage = "route coverage unknown"
    for x in left:
        print(f"  not covered  {x}")
    for x in skipped:
        print(f"  skipped      {x}")
    total, missed = len(m.cells), len(m.missed)
    verdict = "DOES NOT MATCH" if m.bad else "INCOMPLETE" if missed or m.unsure else "MATCHES THE SPEC"
    if missed:
        verdict += f", {missed} OF {total} CELLS NOT CHECKED"
    parts = [f"{sum(c[0] == ' ' for c in m.cells.values())}/{total} answers as expected",
             plural(len(m.bad), "mismatch") + (f" in {plural(len({b[0] for b in m.bad}), 'request')}" if m.bad else "")]
    if m.unsure:
        parts.append(f"{len(m.unsure)} not proved")
    if m.warn:
        parts.append(plural(len(m.warn), "answer") + " with unchecked numbers")
    print(f"\n{verdict}: {', '.join(parts + [coverage])}")
    return 1 if m.bad else 2 if missed or m.unsure else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="run the actor by request matrix; run it from the project root")
    p.add_argument("spec", help="a .json spec, or a .py file with SPEC and an optional request()")
    p.add_argument("--timeout", type=float, default=30, help="seconds to wait for one answer (default 30)")
    Safety.options(p)
    p = sub.add_parser("routes", help="list routes found in the code")
    p.add_argument("folder", nargs="?", default=".")
    a = ap.parse_args()
    sys.dont_write_bytecode = True
    try:
        if a.cmd == "run":
            return run(a)
        root = Path(a.folder).resolve()
        if not root.is_dir():
            raise Stop(f"not a folder: {a.folder}")
        routes = find_routes(root)
        for m, path, f, sure in routes:
            print(f"{m:<6} {path}  {f}" + ("" if sure else "  (mounted elsewhere, so the start of the path is unknown)"))
        if not routes:
            print("Coverage unknown: no routes were recognised. List them by hand.")
            return 2
        print(f"{len(routes)} routes found by text matching. This is approximate; check for ones it missed.")
        return 0
    except Stop as e:
        print(f"could not check: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        print("could not check: interrupted", file=sys.stderr)
    except Exception as e:      # never let a crash exit 1, which means "problem found"
        print(f"could not check: {type(e).__name__}: {e}. A value in the spec may have the wrong type", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
