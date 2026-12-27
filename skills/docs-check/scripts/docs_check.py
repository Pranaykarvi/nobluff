#!/usr/bin/env python3
"""Check that Markdown docs still match the project they describe. Standard library only.

Static by default: links, anchors, file paths, commands, script names, flags,
environment variables, and Python imports and call signatures are compared with
the files on disk. Nothing in the project is executed.

With --run, code blocks are also executed in a temporary copy. That is a copy,
not a sandbox: only use it on projects whose code you would run anyway.

Exit codes: 0 nothing wrong found, 1 something is wrong, 2 could not check.
"""
import ast
import difflib
import html
import json
import shlex
import site
import textwrap
import unicodedata
from urllib.parse import unquote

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

PRUNE = {".git", ".hg", ".svn", ".nobluff", "node_modules", "venv", ".venv", "env", "__pycache__", "dist", "build",
         "site-packages", "vendor", "third_party", "target", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".next", "coverage"}
DOC_EXT = (".md", ".markdown", ".mdx")
PROSE_EXT = DOC_EXT + (".rst", ".txt", ".adoc")
HISTORY = re.compile(r"^(change(s|log)|history|news|release[-_ ]?notes|releases|migrat\w*|upgrad\w*)\b", re.I)
NOT_DOCS = re.compile(r"(^|/)(tests?|__tests__|fixtures?|testdata|templates?|snapshots?)/|(^|/)\.github/(?!contributing)|^licen[cs]e", re.I)
KINDS = ("links", "file paths", "commands", "script names", "command options", "environment variables", "Python examples", "JavaScript examples", "example runs")
OUTPUT = {"build", "dist", "env", "target", "coverage", "vendor"}   # often generated, sometimes real source
TESTISH = re.compile(r"(^|/)(tests?|__tests__|spec|docs?|examples?)/|(^|/)(test_[^/]*|conftest)\.py$|\.(test|spec)\.\w+$")
STALE = re.compile(r"\b(deprecated|removed|previously|no longer|formerly|used to be|renamed|legacy|migrat\w+|upgrading|old (?:way|api|name|version))\b"
                   r"|(?:^|#|//|\*)\s*(?:before|old|wrong|bad|don't|incorrect)\b\s*[:(]?", re.I)
MAYBE = re.compile(r"\b(?:creat(?:e|es|ed|ing)|generat(?:e|es|ed|ing)|writ(?:e|es|ten|ing)|sav(?:e|es|ed|ing)|produc(?:e|es|ed|ing)|outputs? (?:to|goes)|"
                   r"(?:name|call) (?:it|this|them|the file)|named? (?:the|your) \w+|add an?|put (?:it|this|them)|will (?:be|contain|appear)|"
                   r"if (?:present|you have|it exists)|(?:is|are) (?:git-?)?ignored|does(?:n't| not) exist)\b", re.I)
CODE_EXT = re.compile(r"\.(?:py|pyi|[cm]?[jt]sx?|go|rs|rb|java|kt|php|c|cc|cpp|h|hpp|cs|swift|ex|exs|scala)$")
PLACE = re.compile(r"<[^<>]*>|\{[^}]*\}|\$\w|\$\(|%[A-Z_]+%|\.\.\.|…|\*|\bX{2,}\b|\bpath/to\b|\bYYYY|^/|^~|\s")
PLACE_PART = re.compile(r"(foo|bar|baz|qux|xx+|path|your|my|some|any|name|filename|example|sample|url|link|file|dir|folder|hello|demo|todo)(\.\w+)?"
                        r"|(your|my|some|new|foo|bar|example)[-_].*", re.I)
SHELL = {"bash", "sh", "shell", "zsh", "console", "shell-session", "shellsession", "sh-session", "terminal", "bash-session"}
PY = {"python", "py", "python3", "py3", "pycon", "python-repl", "ipython", "doctest"}
JS = {"js", "javascript", "mjs", "cjs", "node", "jsx", "ts", "typescript", "tsx"}
KNOWN_ENV = re.compile(r"^(PATH|HOME|USER|SHELL|LANG|LC_\w+|TERM|EDITOR|PWD|TMPDIR|CI|DEBUG|NODE_\w+|NPM_\w+|PYTHON\w*|PIP_\w+|UV_\w+|VIRTUAL_ENV|JAVA_\w+|"
                       r"GO\w+|CARGO_\w+|RUST_?\w*|AWS_\w+|GITHUB_\w+|GH_\w+|GOOGLE_\w+|GCP_\w+|AZURE_\w+|DOCKER_\w+|COMPOSE_\w+|KUBE\w+|XDG_\w+|LD_\w+|DYLD_\w+|"
                       r"[A-Z]+_PROXY|NO_COLOR|FORCE_COLOR|SSL_\w+|CC|CXX|CFLAGS|CXXFLAGS|LDFLAGS|CUDA_\w+|OPENAI_\w+|ANTHROPIC_\w+|HF_\w+|PG\w+|POSTGRES_\w+|MYSQL_\w+)$")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
NPM_BUILTIN = set("access add audit bin bugs cache ci config create dedupe deprecate dlx docs exec explain fund global help import info init install i "
                  "link list login logout ls node outdated owner pack patch prune publish rebuild remove run self-update set stage store uninstall "
                  "unlink up update upgrade upgrade-interactive version view why workspace workspaces x".split())
# Anything matching these is never executed by --run.
UNSAFE = [
    ("installs something", r"\b(?:pip3?|pipx|uv|poetry|conda|npm|pnpm|yarn|bun|gem|cargo|brew|apt|apt-get|dnf|yum|apk|go)[ \t]+(?:[^\s;|&]+[ \t]+){0,6}?(?:install|add|get|ci|sync|i)\b|\bnpx\b|\bbunx\b|\buvx\b|setup\.py"),
    ("deletes something", r"\brm\b|\brmdir\b|\bunlink\b|\brmtree\b|os\.remove|\.rmSync|fs\.\w*rm\b|\bshred\b|\bgit\s+(?:clean|reset|checkout|restore)\b|\bDROP\s+TABLE\b|\btruncate\b|\.(?:delete|destroy|purge|drop)\w*\s*\(|-delete\b"),
    ("moves or renames something", r"\bshutil\b[\s\S]*\bmove\b|\bos\.(?:rename|renames|replace|link|symlink)\b|from os import[^\n]*\b(?:rename|renames|replace|link|symlink)\b"
                                   r"|\.rename(?:Sync)?\((?!\s*(?:columns|index|axis|\{))|\.(?:symlink|hardlink|link)_to\(|\bfs\w*\.(?:cp|link|symlink)(?:Sync)?\(|(?:^|[\n;&|])\s*mv\s"),
    ("publishes or sends something", r"\b(?:publish|deploy|twine|git\s+(?:push|commit|tag))\b|\.(?:publish|deploy|send|send_?mail|sendmail)\s*\(|smtplib"),
    ("uses sudo", r"\bsudo\b|\bdoas\b|\bsu\s+-"),
    ("uses the network", r"\w+://|\b(?:curl|wget|ssh|scp|rsync|nc|telnet|ping|docker|podman|kubectl|terraform|helm|aws|gcloud|az|gh)\s|\bgit\s+(?:clone|fetch|pull)\b"
                         r"|\b(?:requests|httpx|aiohttp|urllib|urllib3|socket|http\.client|ftplib|paramiko|boto3|psycopg2?|redis|pymongo)\b|\bfetch\s*\(|\baxios\b|require\(['\"](?:node:)?(?:https?|net|dns)['\"]\)|from ['\"](?:node:)?(?:https?|net|dns)['\"]"),
    ("starts other programs", r"\bsubprocess\b|os\.(?:system|popen|exec\w+|spawn\w+|kill)|child_process|\bkill(?:all)?\b"),
    ("uses a path outside the project", r"['\"\s=>](?:/(?:etc|usr|home|Users|var|opt|root|bin|sbin|Library|mnt|srv)\b|~/)"),
]
UNSAFE = [(why, re.compile(rx, re.I if "DROP" in rx else 0)) for why, rx in UNSAFE]
SAFE_CMDS = set("echo printf cat ls head tail wc sort uniq grep cut tr mkdir touch cp true false test pwd export cd diff seq date basename dirname jq :".split())


def norm(p):
    return os.path.normpath(str(p)).replace(os.sep, "/")


def close(name, options, cutoff=0.7):
    m = difflib.get_close_matches(name, list(options), 1, cutoff)
    return f"; did you mean {m[0]}?" if m else ""


def existing(name, options, what):
    """Name the closest match, then what there is to choose from."""
    names = sorted(options)
    more = f" and {len(names) - 8} more" if len(names) > 8 else ""
    return close(name, names, 0.6) + (f"; existing {what} are {', '.join(names[:8])}{more}" if names else f"; there are no {what}")


def placeholder(s):
    return bool(PLACE.search(s)) or any(PLACE_PART.fullmatch(p) for p in s.split("/") if p)


TOP_FOLDERS = {"tmp", "private", "etc", "usr", "home", "Users", "var", "opt", "root", "bin", "sbin", "lib", "Library", "Applications", "System", "Volumes", "mnt", "media", "srv", "run",
               "dev", "proc", "sys", "boot", "data"}
FILE_CALL = re.compile(r"\bopen\b|\bPath\b|\bos\.|\bshutil\b|\bglob\b|mkdir|makedirs|chdir|write|read|copy|save|load|\bfs\w*\.|File")


def leaves_copy(text):
    """A quoted path that is absolute, or climbs out with "..". Web routes such as "/users" are let through unless a file call is on the line."""
    here = TOP_FOLDERS | set(os.listdir("/"))
    for line in text.split("\n"):
        for m in re.finditer(r"['\"`]/([^/'\"`\s{]*)", line):
            if not line[m.start() + 1:].startswith("/dev/null") and (m.group(1) in here or FILE_CALL.search(line)):
                return True
        if re.search(r"['\"`/]\.\.(?:/|['\"`])", line) and not re.search(r"\brequire\(|\bfrom\s+['\"]|\bimport\s*\(?['\"]", line):
            return True
    return False


def unsafe(text):
    return next((why for why, rx in UNSAFE if rx.search(text)), None) or ("uses a path outside the project" if leaves_copy(text) else None)


# ---------------------------------------------------------------- Markdown

class Block:
    def __init__(self, line, lang, info):
        self.line, self.lang, self.info, self.lines = line, lang, info, []

    @property
    def text(self):
        return textwrap.dedent("\n".join(self.lines))


class Doc:
    def __init__(self, path, rel):
        self.path, self.rel = path, rel
        raw = path.read_text("utf-8", "replace").replace("\r\n", "\n")
        self.raw = raw
        self.blocks, self.prose, self.heads = [], {}, []
        self.history = bool(HISTORY.match(path.name))
        text = self._hide_comments(raw)
        lines = text.split("\n")
        start = 0
        if lines and lines[0].strip() == "---":
            end = next((i for i, l in enumerate(lines[1:200], 1) if l.strip() in ("---", "...")), 0)
            start = end + 1 if end else 0
        cur = fence = None
        for n, line in enumerate(lines[start:], start + 1):
            body = re.sub(r"^\s*(?:>\s?)+(?!>)", "", line) if re.match(r"^ {0,3}> ?", line) and not line.lstrip().startswith(">>>") else line
            if cur:
                if re.match(r"^\s*" + re.escape(fence[0]) + "{%d,}\\s*$" % len(fence), body):
                    self.blocks.append(cur)
                    cur = None
                else:
                    cur.lines.append(body)
                continue
            m = re.match(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?(`{3,}|~{3,})\s*([^`]*)$", body)
            if m:
                fence = m.group(1)
                info = m.group(2).strip()
                lang = re.match(r"[{.\s]*([\w+-]*)", info).group(1).lower()
                cur = Block(n + 1, lang, info)
                continue
            self.prose[n] = body
            h = re.match(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", body)
            if h:
                self.heads.append((n, len(h.group(1)), h.group(2)))
            elif re.match(r"^\s{0,3}(=+|-{2,})\s*$", body) and self.prose.get(n - 1, "").strip() and "|" not in self.prose[n - 1]:
                self.heads.append((n - 1, 1 if "=" in body else 2, self.prose[n - 1].strip()))
        if cur:
            self.blocks.append(cur)
        self._indented()
        self.blocks.sort(key=lambda b: b.line)
        self.spans = [(n, m.group(2).strip()) for n, l in self.prose.items() for m in re.finditer(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", l)]

    @staticmethod
    def _hide_comments(text):
        """Blank HTML comments that sit outside code fences, keeping line numbers."""
        parts = re.split(r"(?ms)(^[ \t>]*(?:```|~~~).*?^[ \t>]*(?:```|~~~)[ \t]*$)", text)
        for i in range(0, len(parts), 2):
            parts[i] = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group().count("\n"), parts[i], flags=re.S)
        return "".join(parts)

    def _indented(self):
        """Old-style indented blocks, but only those that open with a prompt."""
        run = None
        for n in sorted(self.prose):
            line = self.prose[n]
            if run is None and re.match(r"^(?: {4,}|\t)(?:>>> |\$ )", line):
                run = Block(n, "", "")
            if run is not None:
                if re.match(r"^(?: {4,}|\t)", line) or not line.strip():
                    run.lines.append(line)
                    self.prose[n] = ""
                else:
                    self.blocks.append(run)
                    run = None
        if run is not None:
            self.blocks.append(run)

    def section(self, line):
        """Headings above a line, innermost last."""
        out = []
        for n, level, title in self.heads:
            if n > line:
                break
            while out and out[-1][0] >= level:
                out.pop()
            out.append((level, title))
        return " / ".join(t for _, t in out)

    def near(self, line, back=3):
        return "\n".join(self.prose.get(i, "") for i in range(line - back, line + 1))

    def stale(self, line, text=""):
        return self.history or bool(STALE.search(self.near(line)) or STALE.search(self.section(line)) or STALE.search(text))

    def anchors(self):
        out, seen = set(), {}
        titles = [t for _, _, t in self.heads] + [re.sub(r"<[^>]+>", "", m) for m in re.findall(r"(?is)<h[1-6][^>]*>(.*?)</h[1-6]>", self.raw)]
        for t in titles:
            m = re.search(r"\{[^}]*#([\w:.-]+)[^}]*\}\s*$", t)
            if m:
                out.add(m.group(1).lower())
                t = t[:m.start()]
            s = slug(t)
            k = seen.get(s, 0)
            seen[s] = k + 1
            out.add(f"{s}-{k}" if k else s)
        out |= {a.lower() for a in re.findall(r"""(?:\bid|\bname)\s*=\s*["']([^"']+)["']""", self.raw)}
        out |= {a.lower() for a in re.findall(r"\{[^}\n]*#([\w:.-]+)[^}\n]*\}", self.raw)}
        return out


def slug(title):
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", title)
    t = re.sub(r"\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])", r"\1", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t)).strip().lower()
    t = "".join(c for c in t if c in "-_ " or unicodedata.category(c)[0] in "LNM")
    return t.replace(" ", "-")


def loose(anchor):
    return re.sub(r"[\W_]|\d+$", "", anchor)


def commands(block):
    """Yield (line, words, raw) for each simple command in a shell block."""
    lines = block.text.split("\n")
    prompted = any(re.match(r"\s*(?:\([\w.-]+\)\s*)?[$%❯] ", l) for l in lines)
    if not prompted and block.lang not in SHELL:
        return
    i, heredoc = 0, None
    while i < len(lines):
        n, line = block.line + i, lines[i]
        i += 1
        if heredoc:
            heredoc = None if line.strip() == heredoc else heredoc
            continue
        if prompted:
            m = re.match(r"\s*(?:\([\w.-]+\)\s*)?[$%❯] (.*)", line)
            if not m:
                continue
            line = m.group(1)
        while line.rstrip().endswith("\\") and i < len(lines):
            line = line.rstrip()[:-1] + " " + re.sub(r"^\s*> ", "", lines[i])
            i += 1
        m = re.search(r"<<-?\s*['\"]?(\w+)", line)
        if m:
            heredoc = m.group(1)
        words = split(line)
        while words is None and i < len(lines) and i < n - block.line + 30:
            line += "\n" + lines[i]
            i += 1
            words = split(line)
        yield from ((n, w, line) for w in words or [])


def split(line):
    line = re.sub(r"<([A-Za-z][^<>|&;]*)>", "PLACEHOLDER", line)
    line = re.sub(r"\[(-[^\[\]]*)\]", r"\1", line).replace("…", "...")
    try:
        lx = shlex.shlex(line, posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        words = list(lx)
    except ValueError:
        return None
    out, cur = [], []
    for w in words:
        if w and set(w) <= set("|&;()"):
            out.append(cur)
            cur = []
        else:
            cur.append(w)
    out.append(cur)
    return [c for c in out if c]


# ---------------------------------------------------------------- the project

class Project:
    def __init__(self, root):
        self.root = root
        self.git_ok = self.git("rev-parse", "--is-inside-work-tree") is not None
        top = self.git("rev-parse", "--show-toplevel")
        self.top = Path(top.strip()).resolve() if top else root
        self.files = self._list()
        self.dirs = {norm(p) for f in self.files for p in Path(f).parents} - {"."}
        self.base = {}
        for f in self.files:
            self.base.setdefault(f.rsplit("/", 1)[-1], []).append(f)
        self.words, self.source = set(), {}
        self._names, self._gone, self._deleted = {}, {}, None
        for f in self.files:
            p = root / f
            try:
                if f.lower().endswith(PROSE_EXT) or p.stat().st_size > 1_000_000 or re.search(r"(^|/)(package-lock\.json|yarn\.lock|.*\.lock|.*\.min\.js)$", f):
                    continue
                data = p.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:4096]:
                continue
            text = data.decode("utf-8", "replace")
            self.source[f] = text
            self.words.update(re.findall(r"[A-Za-z0-9_$]+(?:-[A-Za-z0-9_$]+)*", text))
            self.words.update(re.findall(r"[A-Za-z_]\w*", text))
        self.py = PyIndex(self)
        self.js = JsIndex(self)
        self._manifests()
        self._flags()

    def git(self, *a, timeout=20):
        try:
            r = subprocess.run(["git", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false", "-C", str(self.root), *a],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                               env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})  # never download old versions in a partial clone
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None

    def _list(self):
        if self.git_ok:
            out = self.git("ls-files", "-co", "--exclude-standard")
            if out:
                keep = [f for f in out.splitlines() if not (set(f.split("/")[:-1]) & (PRUNE - OUTPUT))]
                return sorted({f for f in keep if (self.root / f).is_file()})
        found = []
        for d, ds, fs in os.walk(self.root):
            ds[:] = [x for x in ds if x not in PRUNE - {"build", "dist", "vendor"}]
            found += [norm(Path(d, f).relative_to(self.root)) for f in fs if Path(d, f).is_file()]  # reading a pipe would hang
        return sorted(found)

    def real(self, path):
        """Exists with this exact spelling, even on a case-insensitive disk."""
        p = Path(norm(path))
        if not p.exists():
            return False
        try:
            parts = p.relative_to(self.top).parts
        except ValueError:
            return True
        cur = self.top
        for part in parts:
            if cur not in self._names:
                self._names[cur] = {unicodedata.normalize("NFC", x) for x in os.listdir(cur)} if cur.is_dir() else set()
            if part != ".." and unicodedata.normalize("NFC", part) not in self._names[cur]:
                return False
            cur = cur / part
        return True

    def find(self, path, *bases):
        path = re.sub(r"^\./", "", path).rstrip("/") or "."
        if any(b is not None and self.real(Path(b) / path) for b in (self.root, *bases)):
            return True
        return any(f.endswith("/" + path) for f in self.files) or any(d == path or d.endswith("/" + path) for d in self.dirs)

    def in_package(self, path, *bases):
        """A code file that would sit beside other code in a source folder that exists."""
        folder = norm(path).rpartition("/")[0]
        if not folder or not CODE_EXT.search(path):
            return False
        ext = Path(path).suffix
        spots = {folder} | {norm(os.path.relpath(Path(b) / folder, self.root)) for b in bases} | {x for x in self.dirs if x.endswith("/" + folder)}
        return any(not TESTISH.search(x + "/") and any(f.rpartition("/")[0] == x and f.endswith(ext) for f in self.files) for x in spots)

    def suggest(self, path):
        """The existing file somebody most likely meant."""
        path = norm(path)
        name = path.rsplit("/", 1)[-1]
        same = [f for f in self.files if f != path and f.rsplit("/", 1)[-1].lower() == name.lower()]
        if len(same) != 1:
            lower = {f.lower(): f for f in same or self.files if f != path}
            best = [lower[x] for x in difflib.get_close_matches(path.lower(), list(lower), 1, 0.8)]
            stem = lambda f: f.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
            same = [f for f in best if same or difflib.SequenceMatcher(None, stem(f), stem(path)).ratio() >= 0.7]
        return f"; did you mean {same[0]}?" if same else ""

    def ignored(self, path):
        return bool(self.git_ok and self.git("check-ignore", "-q", "--no-index", "--", path) is not None)

    def deleted(self, path):
        """The commit that deleted a path, if git remembers it."""
        if self._deleted is None:
            self._deleted = {}
            sha = ""
            out = self.git("log", "--no-renames", "--diff-filter=D", "--name-only", "--relative", "--format=%x01%h") if self.git_ok else ""
            for l in (out or "").splitlines():
                if l.startswith("\x01"):
                    sha = l[1:]
                elif l:
                    self._deleted.setdefault(l, sha)
        path = norm(path)
        return self._deleted.get(path) or next((s for f, s in self._deleted.items() if "/" in path and f.endswith("/" + path)), None)

    def gone(self, name):
        """The commit that removed a name from the code. None if it's still there or never was."""
        if not self.git_ok or len(self._gone) > 40 and name not in self._gone:
            return None
        if name not in self._gone:
            rx = r"(^|[^A-Za-z0-9_-])" + re.sub(r"([^\w-])", r"\\\1", name) + r"([^A-Za-z0-9_-]|$)"
            here = re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])")
            sha = None
            if not any(here.search(t) for t in self.source.values()):
                out = self.git("log", "-1", "--format=%h", "--pickaxe-regex", "-S" + rx, "--", ".", *[f":(exclude)*{e}" for e in PROSE_EXT])
                sha = (out or "").strip() or None
            self._gone[name] = sha
        return self._gone[name]

    def _manifests(self):
        self.npm, self.npm_names, self.deps, self.entries, self.npm_text = {}, {}, set(), {}, {}
        self.clis, self.entry = {}, {}
        names = {self.root.name}
        for f in self.base.get("package.json", []):
            try:
                d = json.loads(self.source.get(f, ""))
            except ValueError:
                continue
            if not isinstance(d, dict) or TESTISH.search(f):
                continue
            here = norm(Path(f).parent)
            self.npm[here] = set(d.get("scripts") or {})
            for k, v in (d.get("scripts") or {}).items():
                self.npm_text.setdefault(k, set()).add((here, str(v)))
            for k in ("dependencies", "devDependencies", "peerDependencies"):
                self.deps |= set(d.get(k) or {})
            name = d.get("name")
            if isinstance(name, str):
                self.npm_names[name] = here
                self.entries[name] = [norm(Path(here) / x) for x in re.findall(r'"(\./[^"*]+|[^"*]+\.[cm]?[jt]s)"', json.dumps([d.get(k) for k in ("main", "module", "exports")]))] or [norm(Path(here) / "index.js")]
                names.add(name.split("/")[-1])
            b = d.get("bin")
            b = {name.split("/")[-1]: b} if isinstance(b, str) and isinstance(name, str) else b
            for k, v in (b if isinstance(b, dict) else {}).items():
                self.clis[k] = norm(Path(here) / str(v))
                self.entry[k] = ("node", self.clis[k])
        for f in self.base.get("pyproject.toml", []) + self.base.get("setup.cfg", []) + self.base.get("setup.py", []):
            if TESTISH.search(f):
                continue
            t = self.source.get(f, "")
            m = re.search(r"""^\s*name\s*=\s*["']?([\w.-]+)""", t, re.M)
            if m:
                names.add(m.group(1))
            table = ""
            for s in re.finditer(r"(?ms)^\[(?:project\.scripts|tool\.poetry\.scripts)\]\s*$(.*?)(?=^\[|\Z)", t):
                table += s.group(1)
            if "console_scripts" in t:
                table += t[t.index("console_scripts"):]
            for k, mod, fn in re.findall(r"""["']?([\w.-]+)["']?\s*=\s*["']?([\w.]+):([\w.]+)""", table):
                self.clis[k] = None
                self.entry[k] = ("python", mod, fn)
        for f in self.base.get("Cargo.toml", []):
            t = self.source.get(f, "")
            m = re.search(r"""^\s*name\s*=\s*"([\w-]+)""", t, re.M)
            if m and (norm(Path(f).parent / "src/main.rs") in self.files or "[[bin]]" in t):
                self.clis.setdefault(m.group(1), None)
        remote = self.git("config", "--get", "remote.origin.url") if self.git_ok else None
        if remote:
            names.add(re.sub(r"\.git$", "", remote.strip().rstrip("/")).split("/")[-1])
        self.names = {re.sub(r"[-_.]", "-", n).lower() for n in names if n}
        self.make, self.make_open = {}, set()
        for name in ("Makefile", "makefile", "GNUmakefile"):
            for f in self.base.get(name, []):
                t, d = self.source.get(f, ""), norm(Path(f).parent)
                self.make[d] = {x for m in re.finditer(r"^([^\s#:=][^:=#\n]*):(?![:=])", t, re.M) for x in m.group(1).split()}
                if re.search(r"^\s*-?include\b|\$\(eval|^\s*%:|^[^\t\n]*%[^\n]*:", t, re.M) or any("$" in x for x in self.make[d]):
                    self.make_open.add(d)
        self.just, self.just_open = {}, set()
        for name in ("justfile", "Justfile", ".justfile"):
            for f in self.base.get(name, []):
                t, d = self.source.get(f, ""), norm(Path(f).parent)
                self.just[d] = set(re.findall(r"^@?([A-Za-z_][\w-]*)(?:\s+[^:=\n]*(?:=[^:\n]*)?)?:(?!=)", t, re.M)) | set(re.findall(r"^alias\s+([\w-]+)", t, re.M))
                if re.search(r"^(import|mod)\b", t, re.M):
                    self.just_open.add(d)

    def _flags(self):
        """Collect the options the project's own command-line parsers accept."""
        self.flags, self.flag_open, self.subs, self.subs_open = {}, set(), set(), False
        for f, t in self.source.items():
            if f.endswith(".py") and not TESTISH.search(f) and re.search(r"add_argument|\.option\(|add_option|typer|\bfire\b|docopt|[^.]option\(", t):
                tree = self.py.tree(f)
                got = set()
                for c in ast.walk(tree) if tree else ():
                    if not isinstance(c, ast.Call):
                        continue
                    fn = getattr(c.func, "attr", getattr(c.func, "id", ""))
                    if fn in ("add_argument", "option", "add_option"):
                        lits = [a.value for a in c.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                        for a in lits:
                            got |= {x.strip() for x in re.split(r"[/;\s]+", a) if x.strip().startswith("-")}
                        if any(isinstance(k.value, (ast.Attribute, ast.Name)) and "BooleanOptionalAction" in ast.dump(k.value) for k in c.keywords):
                            got |= {"--no-" + a[2:] for a in lits if a.startswith("--")}
                        if fn == "option" and any(isinstance(x, ast.Starred) for x in c.args):
                            self.flag_open.add(f)
                        if fn != "option" and (len(lits) < len(c.args) or any(k.arg is None for k in c.keywords)):
                            self.flag_open.add(f)
                    elif fn == "add_parser":
                        if c.args and isinstance(c.args[0], ast.Constant):
                            self.subs.add(c.args[0].value)
                            self.subs |= {e.value for k in c.keywords if k.arg == "aliases" for e in getattr(k.value, "elts", []) if isinstance(e, ast.Constant)}
                        else:
                            self.subs_open = True
                if got:
                    self.flags[f] = got
                if re.search(r"parse_known_args|REMAINDER|ignore_unknown_options|\bUNPROCESSED\b|\btyper\b|\bfire\b|docopt|parents\s*=|fromfile_prefix|sys\.argv\[", t):
                    self.flag_open.add(f)

    def flag_known(self, flag):
        n = flag.lstrip("-")
        n2 = n[3:] if n.startswith("no-") else n
        camel = re.sub(r"-(\w)", lambda m: m.group(1).upper(), n2)
        return any(w in self.words for w in (n, n2, n2.replace("-", "_"), camel, camel[:1].upper() + camel[1:]))


class PyIndex:
    """Just enough of a Python name resolver to check documented imports and calls."""

    def __init__(self, project):
        self.p, self.mods, self.trees, self.tops = project, {}, {}, {}
        homes = {"", "src"}
        for f in project.files:
            if f.endswith(("pyproject.toml", "setup.py", "setup.cfg")) and "/" in f and not TESTISH.search(f):
                homes |= {norm(Path(f).parent), norm(Path(f).parent / "src")}
        for f in project.files:
            if not f.endswith(".py"):
                continue
            for h in sorted(homes, key=len, reverse=True):
                if h and not f.startswith(h + "/"):
                    continue
                parts = (f[len(h) + 1:] if h else f)[:-3].split("/")
                top = parts[0]
                if top in ("tests", "test", "docs", "doc", "examples", "setup", "conftest", "scripts", "benchmarks"):
                    break
                if len(parts) > 1 and f"{h + '/' if h else ''}{top}/__init__.py" not in project.base.get("__init__.py", []):
                    break
                self.tops.setdefault(top, len(parts) > 1)
                self.mods.setdefault(".".join(parts[:-1] if parts[-1] == "__init__" else parts), f)
                break

    def tree(self, f):
        if f not in self.trees:
            try:
                self.trees[f] = ast.parse(self.p.source.get(f, ""))
            except (SyntaxError, ValueError, RecursionError):
                self.trees[f] = None
        return self.trees[f]

    def scope(self, tree):
        """Top-level statements, including those inside if, try and with."""
        todo = list(tree.body)
        while todo:
            s = todo.pop(0)
            yield s
            if isinstance(s, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                for k in ("body", "orelse", "finalbody"):
                    todo += getattr(s, k, [])
                for hd in getattr(s, "handlers", []):
                    todo += hd.body

    def absolute(self, mod, node):
        if not node.level:
            return node.module or ""
        parts = mod.split(".")
        if not self.mods.get(mod, "").endswith("__init__.py"):
            parts = parts[:-1]
        parts = parts[:len(parts) - (node.level - 1)]
        return ".".join(parts + ([node.module] if node.module else []))

    def resolve(self, mod, name, seen=()):
        """('module'|'func'|'class'|'other'|'unknown', detail), or None when the name isn't there."""
        if (mod, name) in seen or len(seen) > 20:
            return "unknown", None
        seen = (*seen, (mod, name))
        f = self.mods.get(mod)
        if f is None:
            return "unknown", None
        tree = self.tree(f)
        if tree is None:
            return "unknown", None
        hits, unsure = [], bool(re.search(r"\bglobals\(\)|\bsetattr\(|sys\.modules\[|lazy_loader|attach_stub|exec\(", self.p.source[f]))
        for s in self.scope(tree):
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                unsure |= s.name == "__getattr__"
                if s.name == name:
                    hits.append(("func", s))
            elif isinstance(s, ast.ClassDef) and s.name == name:
                hits.append(("class", s))
            elif isinstance(s, ast.Import):
                for a in s.names:
                    if (a.asname or a.name.split(".")[0]) == name:
                        t = a.name if a.asname else a.name.split(".")[0]
                        hits.append(("module", t) if t in self.mods else ("other", None))
            elif isinstance(s, ast.ImportFrom):
                src = self.absolute(mod, s)
                for a in s.names:
                    if a.name == "*":
                        r = self.resolve(src, name, seen) if src in self.mods else ("unknown", None)
                        if r and r[0] == "unknown":
                            unsure = True
                        elif r:
                            hits.append(r)
                    elif (a.asname or a.name) == name:
                        if src == mod and f"{src}.{a.name}" in self.mods:
                            hits.append(("module", f"{src}.{a.name}"))
                        elif f"{src}.{a.name}" in self.mods and self.resolve(src, a.name, seen) in (None, ("module", f"{src}.{a.name}")):
                            hits.append(("module", f"{src}.{a.name}"))
                        elif src in self.mods:
                            hits.append(self.resolve(src, a.name, seen) or ("unknown", None))
                        else:
                            hits.append(("other", None))
            elif not isinstance(s, (ast.If, ast.Try, ast.With, ast.For, ast.While)):
                if any(isinstance(x, ast.Name) and x.id == name and isinstance(x.ctx, ast.Store) for x in ast.walk(s)):
                    hits.append(("other", None))
            elif isinstance(s, (ast.With, ast.For)):
                heads = [i.optional_vars for i in s.items if i.optional_vars] if isinstance(s, ast.With) else [s.target]
                if any(isinstance(x, ast.Name) and x.id == name for h in heads for x in ast.walk(h)):
                    hits.append(("other", None))
        if len(hits) == 1:
            return hits[0]
        if hits:
            return "other", None
        if f"{mod}.{name}" in self.mods:
            return "module", f"{mod}.{name}"
        if name.startswith("__") or unsure:
            return "unknown", None
        folder = Path(self.p.root / f).parent
        if f.endswith("__init__.py") and any((folder / name).exists() or list(folder.glob(name + s)) for s in (".*",)):
            return "unknown", None
        return None

    def public(self):
        """Names a user of the package is meant to call, as (name, file, line)."""
        out = {}
        for top, pkg in self.tops.items():
            f = self.mods.get(top)
            tree = f and self.tree(f)
            if not tree or not (pkg or top.replace("_", "-").lower() in self.p.names):
                continue
            listed = [e.value for s in tree.body if isinstance(s, ast.Assign) and any(getattr(t, "id", "") == "__all__" for t in s.targets)
                      for e in getattr(s.value, "elts", []) if isinstance(e, ast.Constant) and isinstance(e.value, str)]
            names = listed or [a.asname or a.name for s in tree.body if isinstance(s, ast.ImportFrom) and self.absolute(top, s).split(".")[0] == top for a in s.names]
            names += [s.name for s in tree.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))] if not listed else []
            for n in names:
                r = self.resolve(top, n)
                if not n.startswith("_") and r and r[0] in ("func", "class"):
                    out[n] = (r[1], next((m for m, t in self.trees.items() if t and r[1] in t.body), f))
        return [(n, f, node.lineno) for n, (node, f) in out.items()]


JS_FILE = re.compile(r"\.[cm]?[jt]sx?$")
NODE_BUILTIN = set("assert buffer child_process cluster console constants crypto dgram diagnostics_channel dns events fs http http2 https inspector module net os path "
                   "perf_hooks process punycode querystring readline repl stream string_decoder sys test timers tls tty url util v8 vm wasi worker_threads zlib".split())


def grab(text, i):
    """The text inside the bracket that opens at i, skipping over strings."""
    depth, j, quote = 0, i, ""
    while j < len(text):
        c = text[j]
        if quote:
            if c == "\\":
                j += 1
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if not depth:
                return text[i + 1:j]
        j += 1
    return ""


def pairs(body):
    """(keys with their values, whether all keys could be read) for the inside of an object literal."""
    out, parts, depth, quote, start, j = {}, [], 0, "", 0, 0
    while j < len(body):
        c = body[j]
        if quote:
            if c == "\\":
                j += 1
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and not depth:
            parts.append(body[start:j])
            start = j + 1
        j += 1
    parts.append(body[start:])
    sure = True
    for part in (x.strip() for x in parts):
        m = re.match(r"(?:async\s+|get\s+)?(?:(['\"])(.+?)\1|([\w$-]+))\s*(?::\s*(.*)|\(.*|)$", part, re.S)
        if m:
            out[m.group(2) or m.group(3)] = m.group(4) if m.group(4) is not None else m.group(3) or ""
        elif part:
            sure = False
    return out, sure


class JsIndex:
    """What JavaScript and TypeScript files export, and which command-line options they read."""

    def __init__(self, project):
        self.p, self._exports, self._options, self._text = project, {}, {}, {}

    def text(self, f):
        if f not in self._text:
            t = re.sub(r"(?ms)^[ \t]*/\*.*?\*/", "", self.p.source.get(f, ""))
            self._text[f] = re.sub(r"(?m)^[ \t]*//.*$|(?<=[;,{}()\s])//\s.*$", "", t)
        return self._text[f]

    def find(self, folder, spec):
        base = norm(Path(folder) / spec)
        stem = re.sub(r"\.([cm]?)jsx?$", "", base)
        tries = [base] + ([stem + e for e in (".ts", ".tsx", ".mts", ".cts", ".jsx")] if stem != base else [])
        tries += [base + e for e in (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx", ".mts", ".cts", ".d.ts")] + [f"{base}/index{e}" for e in (".ts", ".tsx", ".js", ".mjs", ".cjs", ".jsx")]
        return next((x for x in tries if x in self.p.source and JS_FILE.search(x)), None)

    def exports(self, f, seen=()):
        """(names, whether that's all of them)."""
        if f in self._exports:
            return self._exports[f]
        if f in seen:
            return set(), True
        t, names, sure, here = self.text(f), set(), True, norm(Path(f).parent)
        for m in re.finditer(r"\bexport\s+(?:declare\s+)?(?:default\b|(?:abstract\s+)?(?:async\s+)?(?:function\s*\*?|class|const\s+enum|const|let|var|enum|interface|type|namespace|module)\s+(?:([\w$]+)|([\[{])))", t):
            if m.group(2):
                names |= set(re.findall(r"[\w$]+(?=\s*(?:[,=]|$))", grab(t, m.start(2)).strip()))
            else:
                names.add(m.group(1) or "default")
            if m.group(1) and re.match(r"export\s+(?:const|let|var)\b", m.group()):   # export const a = 1, b = 2
                names |= set(re.findall(r",\s*([\w$]+)\s*=(?![=>])", t[m.end():].split(";")[0].split("\n\n")[0]))
        for m in re.finditer(r"\bexport\s*(?:type\s*)?\{([^}]*)\}", t):
            names |= {re.split(r"\s+as\s+", x.strip())[-1].replace("type ", "").strip("'\" ") for x in m.group(1).split(",") if x.strip()}
        for m in re.finditer(r"\bexport\s*(?:type\s*)?\*\s*(?:as\s+([\w$]+)\s*)?from\s*['\"]([^'\"]+)['\"]", t):
            if m.group(1):
                names.add(m.group(1))
                continue
            g = self.find(here, m.group(2)) if m.group(2).startswith(".") else None
            more, all_ = self.exports(g, (*seen, f)) if g else (set(), False)
            names |= more - {"default"}
            sure &= all_
        esm = bool(names)
        names |= set(re.findall(r"\bexports\.([\w$]+)\s*=(?!=)", t)) | set(re.findall(r"defineProperty\(\s*(?:module\.)?exports\s*,\s*['\"]([\w$]+)", t))
        for m in re.finditer(r"\bmodule\.exports\s*=\s*(.)", t):
            req = re.match(r"module\.exports\s*=\s*require\(\s*['\"](\.[^'\"]*)['\"]\s*\)\s*(?:;|$)", t[m.start():], re.M)
            g = req and self.find(here, req.group(1))
            if m.group(1) == "{":
                got, all_ = pairs(grab(t, m.start(1)))
                names |= set(got)
                sure &= all_
            elif g:
                more, all_ = self.exports(g, (*seen, f))
                names |= more
                sure &= all_
            else:
                sure = False
        if not esm:
            names.add("default")
            if re.search(r"__exportStar|__export\(|__reExport|\bexports\s*\[|Object\.assign\(\s*(?:module\.)?exports|\(\s*exports\b|\bexports\s*[,)]|\bdefine\(", re.sub(r"defineProperty\(\s*(?:module\.)?exports", "", t)):
                sure = False
        if not names - {"default"} and not esm:
            sure = False
        self._exports[f] = names, sure
        return self._exports[f]

    def options(self, f):
        """(options, state): 'read', 'partly', 'unreadable', or 'none' when the program never looks at its arguments."""
        if f in self._options:
            return self._options[f]
        todo, seen, outside, dynamic = [f], [], set(), False
        while todo and len(seen) < 80:
            g = todo.pop()
            if g in seen or not g:
                continue
            seen.append(g)
            t = self.text(g)
            dynamic |= bool(re.search(r"\b(?:import|require)\(\s*[^'\"\s)]", t))
            for spec in re.findall(r"(?:\bfrom|\bimport|\brequire\(|\bimport\()\s*['\"]([^'\"\n]+)['\"]", t):
                if spec.startswith("."):
                    todo.append(self.find(norm(Path(g).parent), spec))
                    dynamic |= todo[-1] is None and not spec.endswith((".json", ".css"))
                elif not spec.startswith("node:") and spec.split("/")[0] not in NODE_BUILTIN:
                    outside.add(spec)
        t = "\n".join(self.text(g) for g in seen)
        flags, partly = set(), False
        add = lambda k: flags.add(("-" if len(k) == 1 else "--") + re.sub(r"([a-z0-9])([A-Z])", lambda m: m.group(1) + "-" + m.group(2).lower(), k)) if re.fullmatch(r"[A-Za-z][\w-]*", k) else None
        words = lambda v: re.findall(r"['\"]([A-Za-z][\w-]*)['\"]", v)

        def literal(v):
            """An object literal, or the one a name stands for."""
            v = v.strip()
            if v.startswith("{"):
                return pairs(grab(v, 0))
            m = re.search(r"\b(?:const|let|var)\s+" + re.escape(v) + r"\s*(?::[^=\n]+)?=\s*\{", t) if re.fullmatch(r"[\w$]+", v) else None
            return pairs(grab(t, m.end() - 1)) if m else ({}, False)

        if re.search(r"['\"](?:node:)?util['\"]", t):
            for m in re.finditer(r"\bparseArgs\s*(\()", t):
                conf, sure = literal(grab(t, m.start(1)) or "{}")
                opts, all_ = literal(conf.get("options", "?"))
                partly |= not (sure and all_)
                for k, v in opts.items():
                    flags.add("--" + k)
                    flags |= {"-" + x for x in re.findall(r"\bshort\s*:\s*['\"](\w)", v)}
                    if "true" in conf.get("allowNegative", ""):
                        flags.add("--no-" + k)
        for m in re.finditer(r"(?:\.(?:option|requiredOption)|\bnew\s+Option)\(\s*(['\"`])(-.*?)\1", t):
            flags |= set(re.findall(r"(?<![\w-])--?[A-Za-z][\w-]*", re.split(r"\s*[<\[]", m.group(2))[0]))
        if flags and re.search(r"\.version\(", t):
            flags |= {"--version", "-V", "-v"}
        partly |= bool(re.search(r"allowUnknownOption|passThroughOptions|\ballowUnknown\b|\.addOption\(\s*(?!new\b)|\.(?:option|requiredOption)\(\s*[A-Za-z_$`]", t))
        libs = {x if x.startswith("@") else x.split("/")[0] for x in outside}
        if "yargs" in libs:
            for m in re.finditer(r"\.(option|options|alias|boolean|string|number|array|count|demandOption|demand|require|default|describe|nargs|coerce)(\()", t):
                arg = grab(t, m.start(2)).strip()
                if arg.startswith("{"):
                    got, sure = pairs(grab(arg, 0))
                    partly |= not sure
                    for k, v in got.items():
                        add(k)
                        self._aliases(v, add)
                        if m.group(1) == "alias":
                            [add(x) for x in words(v)]
                elif arg[:1] in "['\"":
                    many = arg.startswith("[") or m.group(1) == "alias"
                    [add(x) for x in (words(grab(arg, 0) if arg.startswith("[") else arg) if many else words(arg)[:1])]
                    self._aliases(arg, add)
                elif m.group(1).startswith("option"):
                    partly = True
            [add(x) for x in re.findall(r"\bargv\.([A-Za-z]\w*)", t) if x not in ("slice", "length", "_")]
            flags.add("--version")
            partly |= "commandDir" in t
        for lib in libs & {"minimist", "mri", "yargs-parser", "getopts", "arg", "meow"}:
            for name in re.findall(r"\bimport\s+(?:\*\s*as\s+)?([\w$]+)\s+from\s*['\"]" + re.escape(lib) + r"['\"]|\b([\w$]+)\s*=\s*require\(\s*['\"]" + re.escape(lib) + r"['\"]\s*\)(?!\s*\()", t) or [("", "")]:
                name = name[0] or name[1]
                call = re.escape(name) if name else r"require\(\s*['\"]" + re.escape(lib) + r"['\"]\s*\)"
                for m in re.finditer(r"(?:\b(?:const|let|var)\s+(\{[^}]*\}|[\w$]+)\s*(?::[^=\n]+)?=\s*)?(?<![\w$.])" + call + r"\s*(\()", t):
                    args, var = grab(t, m.start(2)), m.group(1)
                    for i in (x.start() for x in re.finditer(r"\{", args)):
                        got, sure = pairs(grab(args, i))
                        for k, v in got.items():
                            if lib == "arg" and k.startswith("-"):
                                flags.add(k)
                            elif lib == "meow" and k == "flags":
                                for k2, v2 in literal(v)[0].items():
                                    add(k2)
                                    self._aliases(v2, add)
                            elif k in ("boolean", "string", "number", "array"):
                                [add(x) for x in words(v)]
                            elif k in ("alias", "default") and v.startswith("{"):
                                for k2, v2 in pairs(grab(v, 0))[0].items():
                                    add(k2)
                                    [add(x) for x in words(v2) if k == "alias"]
                        break
                    if var and var.startswith("{"):
                        [add(x.split(":")[0].split("=")[0].strip()) for x in var[1:-1].split(",") if "..." not in x]
                        partly |= "..." in var
                    elif var and lib != "meow":
                        uses = r"(?<![\w$.])" + re.escape(var)
                        [add(a or b) for a, b in re.findall(uses + r"(?:\??\.([A-Za-z]\w*)|(?:\?\.)?\[\s*['\"]-{0,2}([\w-]+)['\"]\s*\])", t)]
                        for body in re.findall(r"\{([^{}]*)\}\s*=\s*" + re.escape(var) + r"\b", t):
                            [add(x.split(":")[0].split("=")[0].strip(" '\"\n")) for x in body.split(",")]
                            partly |= "..." in body
                        partly |= bool(re.search(uses + r"\b(?!\s*(?:\??\.|\[|=(?!=)|:))", re.sub(r"\}\s*=\s*" + re.escape(var) + r"\b", "", t)))
                    elif not var:
                        partly = True
        raw = bool(re.search(r"\bprocess\.argv\b|\bBun\.argv\b|\bDeno\.args\b|\bargv\b.*['\"]node:process['\"]", t))
        if raw:
            flags |= {x.rstrip("=") for x in re.findall(r"['\"`](--?[A-Za-z][\w-]*=?)(?=['\"`]|\$\{)", t)} | set(re.findall(r"\^(--[A-Za-z][\w-]*)", t))
            partly |= bool(re.search(r"startsWith\(\s*['\"]--?['\"]|/\^\(?-|(?:indexOf|includes)\(\s*[`'\"]--?(?:\$\{|['\"]\s*\+)", t))
        partly |= bool(flags) and (dynamic or any(x in self.p.npm_names or re.match(r"[~#]|@/", x) for x in outside))
        state = "read" if flags and not partly else "partly" if flags or partly else "none" if not raw and not outside and not dynamic else "unreadable"
        self._options[f] = flags, state
        return self._options[f]

    @staticmethod
    def _aliases(v, add):
        for m in re.finditer(r"\b(?:alias|aliases|shortFlag)\s*:\s*(\[[^\]]*\]|['\"][\w-]+['\"])", v):
            [add(x) for x in re.findall(r"['\"]([\w-]+)['\"]", m.group(1))]


def bad_call(node, call):
    """Why a call can't match a function's signature, or None."""
    if node.decorator_list:
        return None
    if isinstance(node, ast.ClassDef):
        if node.keywords or any(getattr(b, "id", "") != "object" for b in node.bases):
            return None
        inits = [s for s in node.body if isinstance(s, ast.FunctionDef) and s.name in ("__init__", "__new__")]
        if len(inits) != 1 or inits[0].decorator_list:
            return None
        a, skip = inits[0].args, 1
    else:
        a, skip = node.args, 0
    pos = [x.arg for x in getattr(a, "posonlyargs", []) + a.args][skip:]
    only = [x.arg for x in a.kwonlyargs]
    if any(isinstance(x, ast.Constant) and x.value is Ellipsis for x in call.args):
        return None
    starred = any(isinstance(x, ast.Starred) for x in call.args) or any(k.arg is None for k in call.keywords)
    if not a.kwarg:
        for k in call.keywords:
            if k.arg and k.arg not in pos + only:
                return f"{node.name}() has no argument `{k.arg}`" + close(k.arg, pos + only, 0.6)
    if not a.vararg and not starred and len(call.args) > len(pos):
        return f"{node.name}() takes at most {len(pos)} positional argument(s), the docs pass {len(call.args)}"
    if not starred:
        need = pos[:len(pos) - len(a.defaults)] if a.defaults else pos
        given = set(pos[:len(call.args)]) | {k.arg for k in call.keywords}
        missing = [n for n in need if n not in given] + [n for n, d in zip(only, a.kw_defaults) if d is None and n not in given]
        if missing:
            return f"{node.name}() also needs `{missing[0]}`"
    return None


# ---------------------------------------------------------------- static checks

class Checker:
    def __init__(self, project, docs):
        self.p, self.docs = project, docs
        self.found, self.kinds, self.seen = [], dict.fromkeys(KINDS, 0), set()
        self._js_flags, self.js_partly = None, False
        self.cache = {d.path: d for d in docs}
        text = "\n".join(d.raw for d in docs)
        self.doc_words = set(re.findall(r"\w+", text))
        self.doc_flags = set(re.findall(r"(?<![\w-])--?[A-Za-z][\w-]*", text))

    @property
    def checked(self):
        return sum(self.kinds.values())

    def tick(self, kind, n=1):
        self.kinds[kind] += n

    def add(self, kind, doc, line, msg, topic):
        if (kind, doc.rel, line, msg) not in self.seen:
            self.seen.add((kind, doc.rel, line, msg))
            self.found.append({"kind": kind, "file": doc.rel, "line": line, "message": msg, "topic": topic})

    def broken(self, doc, line, msg, topic, sure, text=""):
        if doc.stale(line, text):
            sure, msg = False, msg + " (the text around it talks about old versions)"
        self.add("wrong" if sure else "check", doc, line, msg, topic)

    def run(self):
        for d in self.docs:
            self.links(d)
            if d.history:
                continue
            self.made = self.user_files(d)
            self.paths(d)
            self.shell(d)
            self.env(d)
            self.python(d)
            self.js(d)

    def user_files(self, d):
        """Files the doc tells the reader to make for themselves."""
        out = set()
        for b in d.blocks:
            out |= set(re.findall(r"""(?:title|file(?:name)?)\s*=\s*["']?([\w./-]+)""", b.info))
            first = b.text.strip().split("\n")[0]
            m = re.match(r"(?:#|//|/\*|--|<!--)\s*(?:file:?\s*)?([\w./-]+\.\w+)\b", first)
            if m:
                out.add(m.group(1))
            out |= set(re.findall(r"(?:>>?|\btouch|\bmkdir(?: -p)?|\s-o|--out(?:put)?[= ]|\btee|\bcp\s+\S+|\bmv\s+\S+)\s*([\w./-]+)", b.text)) if b.lang in SHELL | {""} else set()
        for n, s in d.spans:
            if MAYBE.search(self.sentence(d.prose[n], s)) and re.fullmatch(r"[\w./-]+", s):
                out.add(s)
        return {norm(x) for x in out}

    # links and anchors
    def links(self, d):
        for n, line in d.prose.items():
            line = re.sub(r"(`+)(?!`).+?(?<!`)\1(?!`)", "", line)
            line = re.sub(r"(?<!!)\[\]\([^()\s]*\)", "", line)   # a link with no text can't be clicked
            urls = [m.group(1) or m.group(2) for m in re.finditer(r"\]\(\s*(?:<([^<>]*)>|((?:[^\s()\\]|\\.|\([^\s()]*\))*))(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)", line)]
            urls += re.findall(r"""<(?:a|img|source)\b[^>]*?\b(?:href|src)\s*=\s*["']([^"']+)["']""", line, re.I)
            m = re.match(r"^\s{0,3}\[(?!\^)[^\]]+\]:\s*<?([^\s>]+)", line)
            urls += [m.group(1)] if m else []
            for u in urls:
                if u:
                    self.link(d, n, re.sub(r"\\([()\s_])", r"\1", u))

    def link(self, d, n, url):
        if re.match(r"[a-zA-Z][\w+.-]*:|//", url):
            return
        path, _, frag = url.partition("#")
        path, frag = unquote(path.split("?")[0]), unquote(frag)
        if re.search(r"[<>{}$]|\.\.\.|…|path/to", url) or path in ("url", "link", "URL", "LINK", "...", "path"):
            return self.add("skipped", d, n, f"link `{url}` looks like a placeholder", "link")
        target = d.path
        if path:
            if path.startswith("/"):
                if not self.p.real(self.p.top / path.lstrip("/")):
                    self.tick("links")
                    self.add("check", d, n, f"link `{url}` starts with /; it isn't a path in this repo, so it depends on the website", "link")
                return
            target = Path(norm(d.path.parent / path))
            if self.p.top not in (target, *target.parents):
                return self.add("skipped", d, n, f"link `{url}` leaves the repository", "link")
            self.tick("links")
            if not self.p.real(target):
                alts = [str(target) + e for e in (".md", ".mdx", ".rst", ".ipynb", "/index.md", "/README.md")]
                if target.suffix in (".html", ".htm", ""):
                    alts += [str(target.with_suffix(e)) for e in (".md", ".mdx", ".rst")] if target.name else []
                hit = next((a for a in alts if self.p.real(a)), None)
                if hit:
                    target = Path(hit)
                else:
                    return self.dead_link(d, n, url, path, target)
        elif frag:
            self.tick("links")
        if not frag or target.suffix.lower() not in DOC_EXT or not target.is_file():
            return
        t = self.cache.get(target) or self.cache.setdefault(target, Doc(target, norm(os.path.relpath(target, self.p.root))))
        a = frag.lower()
        a = a[13:] if a.startswith("user-content-") else a
        have = t.anchors()
        if a in have or a in ("", "top", "readme") or a.startswith(":~:") or loose(a) in {loose(h) for h in have}:
            return
        generated = target.suffix == ".mdx" or re.search(r"^:::|\{%|^\.\. |^!!!|<[A-Z]\w+", t.raw, re.M)
        self.broken(d, n, f"link `{url}`: no heading `#{frag}` in {t.rel}" + close(a, have, 0.6), "anchor", not generated)

    def dead_link(self, d, n, url, path, target):
        rel = norm(os.path.relpath(target, self.p.root))
        mods = re.findall(r"^\s*path\s*=\s*(\S+)", (self.p.top / ".gitmodules").read_text("utf-8", "replace"), re.M) if (self.p.top / ".gitmodules").is_file() else []
        if any(rel == m or rel.startswith(m + "/") for m in mods):
            return self.add("skipped", d, n, f"link `{url}` points into a submodule", "link")
        if self.p.ignored(rel):
            return self.add("skipped", d, n, f"link `{url}` points at a git-ignored file, probably generated", "link")
        sha = self.p.deleted(rel)
        why = f", deleted in {sha}" if sha else ""
        why += "; is https:// missing?" if re.match(r"(?:www\.|[\w-]+\.(?:com|org|io|net|dev)/)", path) else ""
        why = why or self.p.suggest(rel) if "https" in why else why + self.p.suggest(rel)
        site_doc = d.path.parent != self.p.root and any((x / c).exists() for x in d.path.parents if self.p.root in (x, *x.parents) for c in
                                                      ("mkdocs.yml", "docusaurus.config.js", "docusaurus.config.ts", ".vitepress", "conf.py", "_config.yml", "astro.config.mjs", "book.toml"))
        sure = not d.history and (bool(sha) or not site_doc)
        self.add("wrong" if sure else "check", d, n, f"link `{url}`: no such file{why}" + (" (in a changelog or migration guide)" if d.history else ""), "link")

    @staticmethod
    def sentence(line, span):
        at = max(line.find(span), 0)
        a = max(line.rfind(x, 0, at) for x in (". ", "; ", "| ")) + 1
        b = min((i for i in (line.find(x, at + len(span)) for x in (". ", "; ", " |")) if i >= 0), default=len(line))
        return line[a:b].replace(span, " ")

    # paths in backticks
    def paths(self, d):
        for n, s in d.spans:
            s = re.sub(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?)$", "", s)
            if not re.fullmatch(r"\.?[\w@.+-]*(?:/[\w@.+-]+)*/?", s) or not re.search(r"/|\.\w+$", s) or re.search(r"^@|^/|^\d+[./]", s):
                continue
            ext = re.search(r"[^/.]\.[A-Za-z]\w{0,5}$", s)
            if not ext and not s.endswith("/") and not self.p.deleted(s):
                continue
            if re.search(r"^[\w-]+(?:\.[\w-]+)*\.(?:com|org|io|dev|net|ai|app|me|co)(?:/|$)", s):
                continue
            if self.p.find(s, d.path.parent) or (self.p.root / s).exists():
                self.tick("file paths")
                continue
            sha = self.p.deleted(s.rstrip("/"))
            top = s.split("/")[0]
            ours = "/" in s.rstrip("/") and top not in (".", "..") and ((self.p.root / top).is_dir() or (d.path.parent / top).is_dir())
            package = self.p.in_package(s, d.path.parent)
            if not sha and not ours and not package:
                continue
            why = "contains a placeholder" if placeholder(s) else "is git-ignored, probably generated" if self.p.ignored(norm(s)) else None
            if not why and not package:
                if norm(s) in self.made or MAYBE.search(self.sentence(d.prose[n], s)):
                    why = "isn't there, but the text says it gets created"
                elif d.stale(n) and not sha:
                    why = "isn't there, but the text is about old versions"
            if why:
                self.add("skipped", d, n, f"path `{s}` {why}", "path")
                continue
            self.tick("file paths")
            self.broken(d, n, f"path `{s}` doesn't exist" + (f", deleted in {sha}" if sha else "") + self.p.suggest(s), "path", bool(sha))

    # commands
    def shell(self, d):
        cwd, cloned, inside = self.p.root, None, False
        if d.path.parent != self.p.root and norm(d.path.parent.relative_to(self.p.root)) in {*self.p.npm, *self.p.make, *self.p.just}:
            cwd = d.path.parent
        for b in d.blocks:
            for n, w, raw in commands(b):
                while w and re.fullmatch(r"[A-Za-z_]\w*=.*", w[0]):
                    w = w[1:]
                if not w:
                    continue
                if w[:2] == ["git", "clone"]:
                    url = next((x for x in w[2:] if not x.startswith("-")), "")
                    repo = re.sub(r"[-_.]", "-", re.sub(r"\.git/?$", "", url.rstrip("/")).split("/")[-1]).lower()
                    cloned = repo in self.p.names or "PLACEHOLDER" in url or placeholder(url.split("://")[-1])
                elif w[0] == "cd" and len(w) > 1:
                    to = w[1].rstrip("/")
                    if cloned is not None:
                        cwd, inside, cloned = (self.p.root if cloned else None), cloned, None
                    elif re.sub(r"[-_.]", "-", to).lower() in self.p.names or to == "PLACEHOLDER" and cwd:
                        cwd = self.p.root if not (self.p.root / to).is_dir() else self.p.root / to
                    elif to in ("..", "-", "../.."):
                        cwd = cwd and self.p.root
                    else:
                        hit = next((x / to for x in (cwd, self.p.root, d.path.parent) if x and (x / to).is_dir()), None)
                        if hit is None and cwd is not None and re.search(r"^[\w./-]+$", to) and self.p.deleted(to):
                            self.broken(d, n, f"`cd {to}`: no such folder", "path", True)
                        cwd = hit
                elif re.search(r"\b(create|init|new|startproject)\b", " ".join(w[:3])) and w[0] not in self.p.clis:
                    cwd = None if re.search(r"^(npx|npm|yarn|pnpm|bun|cargo|django-admin|rails|git|poetry|uv)$", w[0]) else cwd
                elif cwd is not None:
                    self.command(d, n, w, raw, cwd, inside)
        for n, s in d.spans:
            for w in (split(s) or [])[:1]:
                while w and re.fullmatch(r"[A-Za-z_]\w*=.*", w[0]):
                    w = w[1:]
                if len(w) > 1:
                    self.command(d, n, w, s, self.p.root, False)
                elif w and re.fullmatch(r"--[a-z][\w-]+", w[0]) and (self.p.flags or self.js_flags()):
                    self.lone_flag(d, n, w[0])

    def js_flags(self):
        """Every option read by a program that package.json starts."""
        if self._js_flags is None:
            self._js_flags, self.js_partly = set(), False
            files = {v for v in self.p.clis.values() if v in self.p.source}
            for at, text in (x for v in self.p.npm_text.values() for x in v):
                files |= {norm(Path(at) / w) for c in split(text) or [] for w in c if JS_FILE.search(w)} & set(self.p.source)
            for f in files:
                flags, state = self.p.js.options(f)
                self._js_flags |= flags
                self.js_partly |= state in ("partly", "unreadable")
        return self._js_flags

    def lone_flag(self, d, n, flag):
        """A bare `--flag` in prose or an options table."""
        known = set().union(*self.p.flags.values(), self.js_flags())
        if flag in known or flag in ("--help", "--version"):
            self.tick("command options")
            return
        if re.search(re.escape(flag) + r"(?![\w-])", "\n".join(self.p.source.values())):
            return
        full = self.short_for(flag, known)
        if full:
            self.tick("command options")
            return self.add("check", d, n, f"option `{flag}` works only as an abbreviation of {full}, and breaks if another option starts the same way", "flag")
        sha = self.p.gone(flag)
        if sha:
            self.tick("command options")
            self.broken(d, n, f"option `{flag}` isn't in the code any more, removed in {sha}", "flag", True)
        elif not self.p.flag_open and not self.js_partly and re.search(r"\b(options?|flags?|arguments?|cli|command[- ]line)\b", d.section(n), re.I):
            self.tick("command options")
            self.add("check", d, n, f"option `{flag}` isn't defined by any parser here" + close(flag, known), "flag")
        else:
            self.add("skipped", d, n, f"option `{flag}` isn't one the project's commands were seen to take; it may belong to another tool", "flag")

    def command(self, d, n, w, raw, cwd, inside):
        tool, rest = w[0], w[1:]
        here = norm(os.path.relpath(cwd, self.p.root))
        if tool in ("uv", "poetry", "pdm", "hatch", "pipenv") and rest[:1] == ["run"] and len(rest) > 1:
            return self.command(d, n, rest[1:], raw, cwd, inside)
        if tool in ("npx", "bunx") and rest and (rest[0] in self.p.clis or rest[0] in ("tsx", "ts-node", "nodemon")) or tool in ("time", "exec") and rest:
            return self.command(d, n, rest, raw, cwd, inside)
        if tool in ("npm", "yarn", "pnpm", "bun") and not (tool == "bun" and any(JS_FILE.search(x) for x in rest)):
            return self.npm(d, n, tool, rest, inside)
        if tool == "make":
            return self.runner(d, n, "make", rest, here, self.p.make, self.p.make_open)
        if tool == "just":
            return self.runner(d, n, "just", rest, here, self.p.just, self.p.just_open)
        if tool in self.p.clis:
            return self.cli(d, n, tool, rest, None, raw)
        script = None
        if re.fullmatch(r"python(?:3(?:\.\d+)?)?|py", tool):
            if rest[:1] == ["-m"] and len(rest) > 1:
                top = rest[1].split(".")[0]
                if top in self.p.py.tops:
                    self.tick("commands")
                    if rest[1] not in self.p.py.mods:
                        return self.broken(d, n, f"`python -m {rest[1]}`: no such module in the project", "command", self.p.py.tops[top])
                    if self.p.py.mods[rest[1]].endswith("__init__.py") and rest[1] + ".__main__" not in self.p.py.mods:
                        return self.broken(d, n, f"`python -m {rest[1]}`: the package has no __main__.py", "command", True)
                    self.cli(d, n, "python -m " + rest[1], rest[2:], None, raw)
                return
            script = next((i for i, x in enumerate(rest) if not x.startswith("-")), None)
            if script is not None and (rest[script].endswith(".py") is False or "-c" in rest[:script]):
                return
        elif tool in ("node", "nodejs", "tsx", "ts-node", "nodemon", "bun", "deno"):
            script = next((i for i, x in enumerate(rest) if JS_FILE.search(x) and not x.startswith("-") and (not i or rest[i - 1] not in ("-r", "--require", "--import", "--loader", "-e", "--eval", "-p"))), None)
            if script is None and tool == "node" and rest and re.fullmatch(r"(?:\./)?[\w-]+/[\w/-]+", rest[0]):
                script = 0
        elif tool in ("bash", "sh", "zsh", "ruby", "source", "."):
            script = 0 if rest and re.search(r"\.\w+$", rest[0]) and not rest[0].startswith("-") else None
        elif re.fullmatch(r"\.?/?[\w-]+(?:/[\w.-]+)+|\./[\w.-]+", tool) and re.search(r"(?:^|/)[^.]+$|\.(?:sh|bash|py|[cm]?js|ts|rb|pl)$", tool) and "](" not in raw:
            rest, script = w, 0
        elif tool == "cp" and len(rest) == 2 and re.search(r"(example|sample|template|dist)", rest[0]):
            rest, script = rest[:1], 0
        if script is None:
            return
        name = rest[script]
        if name.startswith(("/", "~")) or "PLACEHOLDER" in name or placeholder(name) and not self.p.deleted(name):
            return
        if self.p.find(name, cwd, d.path.parent):
            self.tick("commands")
            f = next((norm(os.path.relpath(Path(c) / name, self.p.root)) for c in (cwd, self.p.root, d.path.parent) if (Path(c) / name).is_file()), None)
            if f:
                self.program(d, n, name, rest[script + 1:], f, raw)
            return
        lone = "/" not in name.lstrip("./") and not self.p.deleted(name) and not inside and tool != "cp"
        if lone or norm(name) in self.made or "node_modules/" in name or self.p.ignored(norm(name)):
            return self.add("skipped", d, n, f"`{name}` isn't there; it looks like the reader's own file or a generated one", "command")
        self.tick("commands")
        sha = self.p.deleted(name)
        clean = re.sub(r"^\./", "", name)
        in_project = "/" in clean and (self.p.root / clean.split("/")[0]).is_dir()
        env_file = tool == "cp" and Path(name).name.startswith(".env")
        self.broken(d, n, f"`{raw.strip()[:80]}`: {name} doesn't exist" + (f", deleted in {sha}" if sha else "") + self.p.suggest(name), "command", bool(sha or in_project or env_file))

    def npm(self, d, n, tool, rest, inside):
        if not self.p.npm:
            return
        args = [x for x in rest if not x.startswith("-")]
        if not args:
            return
        name = None
        if args[0] in ("run", "run-script") and len(args) > 1:
            name = args[1]
        elif args[0] in ("test", "start") and (tool != "bun" or args[0] == "start"):
            name = args[0]
        elif tool in ("yarn", "pnpm") and args[0] not in NPM_BUILTIN and len(rest) and rest[0] == args[0]:
            if args[0] in self.p.deps or not re.fullmatch(r"[\w:-]+", args[0]):
                return
            if not any(args[0] in s for s in self.p.npm.values()) and not close(args[0], set().union(*self.p.npm.values())):
                return
            name = args[0]
        if not name or not re.fullmatch(r"[\w:.@/-]+", name) or name == "PLACEHOLDER" or placeholder(name):
            return
        everything = set().union(*self.p.npm.values())
        if name in everything or name == "start" and "server.js" in self.p.files or tool == "bun" and "." in name:
            self.tick("script names")
            extra = rest[rest.index("--") + 1:] if "--" in rest else rest[rest.index(name) + 1:] if tool != "npm" else []
            texts = self.p.npm_text.get(name, ())
            if any(x.startswith("-") for x in extra) and len(texts) == 1:
                (at, text), = texts
                last = (split(text) or [[]])[-1]
                f = next((norm(Path(at) / x) for x in last if norm(Path(at) / x) in self.p.source and re.search(r"\.(?:py|[cm]?[jt]s)$", x)), None)
                label = f"{tool} {' '.join(rest[:rest.index(name) + 1])}"
                if f:
                    self.program(d, n, label, extra, f, "")
                else:
                    self.unread(d, n, label, [x for x in extra if x.startswith("-")], "that script")
            return
        if any(re.search(r"[\"']" + re.escape(name) + r"[\"']\s*:", b.text) for b in d.blocks):
            return self.add("skipped", d, n, f"script `{name}` is one the docs tell the reader to add", "script")
        self.tick("script names")
        ours = inside or re.match(r"contribut|develop|hacking", d.path.name, re.I) or re.search(r"\b(contribut|develop|hacking|from source|building|tests?|testing)\w*", d.section(n), re.I)
        alike = existing(name, everything, "scripts")
        sha = None if ours else self.p.gone(f'"{name}"')
        self.broken(d, n, f"`{tool} {' '.join(rest)[:50]}`: no `{name}` script in package.json" + (f", removed in {sha}" if sha else "") + alike
                    + ("" if ours or sha else "; ignore this if it means the reader's own app"), "script", bool(ours or sha))

    def runner(self, d, n, tool, rest, here, table, opened):
        it, targets = iter(rest), []
        for x in it:
            if x in ("-C", "--directory", "-d", "--working-directory", "-f", "--file", "--justfile"):
                here = norm(next(it, "."))
                if x in ("-f", "--file", "--justfile"):
                    return
            elif x in ("-j", "-l", "-o", "-W", "--set"):
                nxt = next(it, "")
                if x == "-j" and not nxt.isdigit() and nxt:
                    targets.append(nxt)
            elif not x.startswith("-") and "=" not in x:
                targets.append(x)
        targets = targets[:1] if tool == "just" else targets
        if not targets or not table:
            return
        have = set().union(*table.values())
        for t in targets:
            if t in ("PLACEHOLDER", "...") or "::" in t or not re.fullmatch(r"[\w./-]+", t) or placeholder(t):
                continue
            self.tick("script names")
            if t in have or (tool == "make" and ((self.p.root / here / t).exists() or list((self.p.root / here).glob(t + ".*")))):
                continue
            unsure = opened or here not in table or "CMakeLists.txt" in self.p.base or "configure.ac" in self.p.base
            sha = self.p.gone(t) if unsure else None
            self.broken(d, n, f"`{tool} {t}`: no such {'target' if tool == 'make' else 'recipe'}" + existing(t, {x for x in have if re.match(r"[\w-]+$", x)}, "make targets" if tool == "make" else "just recipes"), "script", not unsure or bool(sha))

    def short_for(self, flag, flags):
        """argparse accepts an unambiguous start of a long option; other parsers don't."""
        if not flag.startswith("--") or not any("add_argument" in self.p.source[f] for f in self.p.flags) or "allow_abbrev" in self.p.words:
            return None
        hits = [k for k in flags if k.startswith(flag)]
        return hits[0] if len(hits) == 1 else None

    def unread(self, d, n, name, options, what):
        if options:
            self.add("skipped", d, n, f"`{name}` not checked: couldn't read which options {what} takes ({', '.join(dict.fromkeys(options))})", "flag")

    @staticmethod
    def given(rest):
        """The options in a command's arguments."""
        out = []
        for x in rest:
            if x in ("--", ">", ">>", "<", "2>", "PLACEHOLDER"):
                break
            m = re.match(r"(--[A-Za-z][\w-]*|-[A-Za-z])(?:=.*)?$", x)
            if m and m.group(1) not in ("--help", "-h"):
                out.append(m.group(1))
        return out

    def program(self, d, n, name, rest, f, raw):
        """Check the options passed to a file in the project."""
        text = self.p.source.get(f, "")
        if f.endswith(".py"):
            return self.cli(d, n, name, rest, f, raw)
        if JS_FILE.search(f) or re.match(r"#!.*\b(?:node|bun|deno|tsx)\b", text):
            return self.js_cli(d, n, name, rest, f)
        lost = []
        for x in self.given(rest):
            if re.search(r"(?<![\w-])" + re.escape(x) + r"(?![\w-])", text):
                self.tick("command options")
            else:
                lost.append(x)
        self.unread(d, n, name, lost, f)

    def js_cli(self, d, n, name, rest, f):
        p, lost = self.p, []
        if f not in p.source:
            stem = re.sub(r"\.[cm]?js$", "", f)
            f = next((x for a in ("dist", "build", "lib", "out") for x in [p.js.find("", re.sub(r"(^|/)" + a + "/", r"\1src/", stem))] if x), None)
        flags, state = p.js.options(f) if f else (set(), "unreadable")
        for x in self.given(rest):
            if x in flags or x.startswith("--no-") and "--" + x[5:] in flags:
                self.tick("command options")
            elif state in ("read", "none"):
                self.tick("command options")
                self.broken(d, n, f"`{name} {x}`: " + ("the program has no such option" + existing(x, flags, "options") if flags else f"{f} never reads command-line options"), "flag", True)
            else:
                sha = p.gone(x)
                if sha or x.startswith("--") and not p.flag_known(x):
                    self.tick("command options")
                    self.broken(d, n, f"`{name} {x}`: nothing in the code mentions this option" + (f", removed in {sha}" if sha else ", though not all its options could be read"), "flag", bool(sha))
                else:
                    lost.append(x)
        self.unread(d, n, name, lost, f or "it")

    def cli(self, d, n, name, rest, script, raw):
        """Check options passed to one of the project's own commands."""
        if isinstance(self.p.clis.get(name), str):
            f = self.p.clis[name]
            return self.program(d, n, name, rest, f, raw) if f in self.p.source else self.js_cli(d, n, name, rest, f)
        p, words, lost = self.p, [], []
        for x in rest:
            if x in ("--", ">", ">>", "<", "2>", "PLACEHOLDER"):
                break
            words.append(x)
        flags = set().union(*p.flags.values()) if p.flags else set()
        opened = bool(p.flag_open)
        if script and script in p.flags:
            if not re.search(r"^\s*(?:from|import)\s+(?:\.|" + "|".join(map(re.escape, p.py.tops)) + r"\b)", p.source[script], re.M) or not p.py.tops:
                flags, opened = p.flags[script], script in p.flag_open
        elif script and p.source.get(script):
            if not re.search(r"^\s*(?:from|import)\s+(?:\.|" + "|".join(map(re.escape, p.py.tops)) + r"\b)", p.source[script], re.M) or not p.py.tops:
                flags, opened = set(re.findall(r"['\"](--?[A-Za-z][\w-]*)=?['\"]", p.source[script])), True
        for x in words:
            m = re.match(r"(--?[A-Za-z][\w-]*)(?:=.*)?$", x)
            if not m or m.group(1) in ("--help", "-h"):
                continue
            f = m.group(1)
            if not f.startswith("--") and len(f) != 2:
                continue
            if f not in flags and (not flags or script and script not in p.flags) and p.flag_known(f):
                lost.append(f)
                continue
            self.tick("command options")
            if f in flags:
                continue
            full = self.short_for(f, flags)
            if full:
                self.add("check", d, n, f"`{name} {f}`: works only as an abbreviation of {full}, and breaks if another option starts the same way", "flag")
                continue
            if not flags or opened:
                if not f.startswith("--") or p.flag_known(f):
                    continue
                sha = p.gone(f)
                self.broken(d, n, f"`{name} {f}`: nothing in the code mentions this option" + (f", removed in {sha}" if sha else ""), "flag", bool(sha))
            elif f == "--version":
                if "version" not in p.words:
                    self.add("check", d, n, f"`{name} --version`: no version option found", "flag")
            else:
                self.broken(d, n, f"`{name} {f}`: the command has no such option" + close(f, flags, 0.6), "flag", True)
        self.unread(d, n, name, lost, script or "it")
        if not script and p.subs and not p.subs_open and words and re.fullmatch(r"[a-z][\w-]+", words[0]):
            self.tick("commands")
            if words[0] not in p.subs and not placeholder(words[0]):
                self.broken(d, n, f"`{name} {words[0]}`: no such subcommand found" + close(words[0], p.subs, 0.6), "command", bool(p.gone(words[0])))

    # environment variables
    @staticmethod
    def table_names(d):
        """Upper-case names in a table column headed Variable, Setting, Name or similar."""
        cells = lambda l: [c.strip(" `*") for c in re.split(r"(?<!\\)\|", l.strip().strip("|"))]
        head = None
        for n in sorted(d.prose):
            line = d.prose[n]
            if "|" not in line:
                head = None
            elif re.fullmatch(r"[\s|:-]+", line) and "-" in line:
                head = cells(d.prose.get(n - 1, ""))
            elif head:
                for title, cell in zip(head, cells(line)):
                    env = re.search(r"\b(?:env\w*|variables?|settings?)\b", title, re.I)
                    if not env and not re.match(r"(?:names?|keys?|config\w*|options?|parameters?)\b", title, re.I):
                        continue
                    single = env or re.search(r"\benv(?:ironment)?\b", d.section(n), re.I)
                    for x in re.split(r"[`,\s]+", cell):
                        if ENV_NAME.fullmatch(x) or single and x == cell and re.fullmatch(r"[A-Z][A-Z0-9]{2,}", x):
                            yield x, n

    def env(self, d):
        cand, unclear = {}, {}
        for b in d.blocks:
            sh = b.lang in SHELL
            dot = b.lang in ("dotenv", "env", "ini", "properties") or ".env" in b.info or (b.lang in ("", "text") and re.search(r"\.env\b", d.near(b.line - 1)))
            for i, l in enumerate(b.text.split("\n")):
                for m in re.finditer(r"(?:^|\s)(?:export|-e|--env)\s+(" + ENV_NAME.pattern + r")=" if sh else r"^(?:export\s+)?(" + ENV_NAME.pattern + r")\s*=" if dot else r"(?!)", l):
                    local = sh and re.search(r"\$\{?" + m.group(1) + r"\b", d.raw)
                    (unclear if local else cand).setdefault(m.group(1), b.line + i)
                m = re.match(r"\s*(?:\$ )?((?:" + ENV_NAME.pattern + r"=\S*\s+)+)([\w./-]+)", l) if sh else None
                if m and m.group(2) in self.p.clis:
                    for k in ENV_NAME.findall(re.sub(r"=\S*", " ", m.group(1))):
                        cand.setdefault(k, b.line + i)
        for n, s in d.spans:
            m = re.fullmatch(r"(export\s+|\$\s*export\s+)?\$?\{?(" + ENV_NAME.pattern + r")\}?(?:=.*)?", s)
            if m:
                told = re.search(r"\b(?:un)?(?:set|export|defin|overrid|configur)\w*\s+(?:the\s+|an?\s+)?`+" + re.escape(s), d.prose[n], re.I)
                clear = m.group(1) or told or re.search(r"\benv(?:ironment)?\b", d.near(n, 2) + " " + d.section(n), re.I)
                (cand if clear else unclear).setdefault(m.group(2), n)
        for k, n in self.table_names(d):
            cand.setdefault(k, n)
        for k, n in unclear.items():
            if k not in cand and k not in self.p.words:
                self.add("skipped", d, n, f"`{k}` isn't in the project, but the text doesn't make clear that it's an environment variable", "env")
        lost = []
        for k, n in cand.items():
            if k in self.p.words:
                self.tick("environment variables")
                continue
            if KNOWN_ENV.match(k) or placeholder(k) or re.match(r"(YOUR|MY|FOO|SOME|EXAMPLE)_", k):
                self.add("skipped", d, n, f"environment variable `{k}` isn't in the project; the name is " + ("one other tools use" if KNOWN_ENV.match(k) else "a placeholder"), "env")
                continue
            parts = k.split("_")
            if any("_".join(parts[:i]) + "_" in self.p.words for i in range(1, len(parts))):
                self.add("skipped", d, n, f"environment variable `{k}`: the code builds names from a prefix", "env")
                continue
            self.tick("environment variables")
            lost.append((n, k))
        many = [x for x in lost if not self.p.gone(x[1])]
        if len(many) > 5:
            lost, first, last = [x for x in lost if x not in many], many[0], many[-1]
            self.add("check", d, first[0], f"{len(many)} environment variables, from `{first[1]}` to `{last[1]}`, aren't in the project; a dependency may read them or the code may build their names", "env")
        for n, k in lost:
            sha = self.p.gone(k)
            vars_ = {w for w in self.p.words if ENV_NAME.fullmatch(w)}
            self.broken(d, n, f"environment variable `{k}`: nothing in the project reads it" + (f", removed in {sha}" if sha else "; a dependency might") + close(k, vars_, 0.75), "env", bool(sha))

    # Python examples
    def python(self, d):
        py, names, funcs = self.p.py, {}, {}
        for b in d.blocks:
            pieces = python_pieces(b)
            if pieces is None:
                continue
            for line, src in pieces:
                try:
                    tree = compile(src, "<doc>", "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT, dont_inherit=True)
                except (SyntaxError, ValueError) as e:
                    if ">>>" not in b.text and not re.search(r"\.\.\.|…|<[^>\n]+>|^\s*[!%]|^\s*(?:return|yield)\b", src, re.M):
                        self.tick("Python examples")
                        self.add("check", d, line + max((getattr(e, "lineno", 1) or 1) - 1, 0), f"Python example doesn't parse: {getattr(e, 'msg', e)} (fine if it's a fragment)", "example")
                    continue
                self.py_tree(d, b, tree, line, names, funcs)
        for n, s in d.spans:
            m = re.fullmatch(r"([A-Za-z_]\w*(?:\.\w+)+)(\(.*\))?", s)
            if m and m.group(1).split(".")[0] in py.tops and m.group(1) not in self.p.py.mods and not self.p.base.get(s):
                parts, mod = m.group(1).split("."), ""
                while parts and (mod + "." + parts[0]).lstrip(".") in py.mods:
                    mod = (mod + "." + parts.pop(0)).lstrip(".")
                if parts and mod:
                    self.tick("Python examples")
                    sha = self.p.gone(parts[0]) if py.resolve(mod, parts[0]) is None else None
                    if sha or (m.group(2) and py.resolve(mod, parts[0]) is None):
                        self.broken(d, n, f"`{s[:60]}`: {mod} has no `{parts[0]}`" + (f", removed in {sha}" if sha else ""), "example", bool(sha))

    def py_tree(self, d, b, tree, line, names, funcs):
        py = self.p.py
        at = lambda node: line + node.lineno - 1
        firm = lambda mod: py.tops.get(mod.split(".")[0], False) or mod.split(".")[0].replace("_", "-").lower() in self.p.names
        for x in ast.walk(tree):
            if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store) or isinstance(x, ast.arg):
                k = x.id if isinstance(x, ast.Name) else x.arg
                names.pop(k, None), funcs.pop(k, None)
            elif isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.pop(x.name, None), funcs.pop(x.name, None)
        for x in ast.walk(tree):
            if isinstance(x, ast.Import):
                for a in x.names:
                    top = a.name.split(".")[0]
                    if top not in py.tops:
                        continue
                    self.tick("Python examples")
                    if a.name not in py.mods and not (py.tops[top] and (self.p.root / a.name.replace(".", "/")).exists()):
                        self.broken(d, at(x), f"`import {a.name}`: no such module", "example", firm(a.name) and not self.maybe_built(a.name), b.text)
                    names[a.asname or top] = a.name if a.asname else top
            elif isinstance(x, ast.ImportFrom) and not x.level and (x.module or "").split(".")[0] in py.tops:
                self.tick("Python examples")
                if x.module not in py.mods:
                    self.broken(d, at(x), f"`from {x.module} import ...`: no such module", "example", firm(x.module) and not self.maybe_built(x.module), b.text)
                    continue
                for a in x.names:
                    if a.name == "*":
                        continue
                    r = py.resolve(x.module, a.name)
                    if r is None:
                        self.missing(d, at(x), x.module, a.name, firm(x.module), b)
                    elif r[0] == "module":
                        names[a.asname or a.name] = r[1]
                    elif r[0] in ("func", "class"):
                        funcs[a.asname or a.name] = (r[1], x.module)
        for x in ast.walk(tree):
            if isinstance(x, ast.Attribute):
                chain, node = [], x
                while isinstance(node, ast.Attribute):
                    chain.append(node.attr)
                    node = node.value
                if not isinstance(node, ast.Name) or node.id not in names or not isinstance(x.ctx, ast.Load):
                    continue
                mod, r = names[node.id], ("module", names[node.id])
                for part in reversed(chain):
                    if r is None or r[0] != "module":
                        r = ("other", None)
                        break
                    mod, r = r[1], py.resolve(r[1], part)
                    if r is None:
                        self.tick("Python examples")
                        self.missing(d, at(x), mod, part, firm(mod), b)
                        r = ("other", None)
                        break
                x._hit = (r, mod)
                self.tick("Python examples", r is not None and r[0] in ("func", "class"))
        for x in ast.walk(tree):
            if isinstance(x, ast.Call):
                r, mod = getattr(x.func, "_hit", (None, ""))
                if isinstance(x.func, ast.Name) and x.func.id in funcs:
                    r, mod = ("func", funcs[x.func.id][0]), funcs[x.func.id][1]
                if r and r[0] in ("func", "class"):
                    why = bad_call(r[1], x)
                    if why:
                        self.broken(d, at(x), f"example call doesn't fit the code: {why}", "example", firm(mod), b.text)

    def maybe_built(self, mod):
        """Compiled or generated modules leave no .py file to look at."""
        return bool(re.search(r"ext_modules|cythonize|maturin|pybind11|meson-python", "\n".join(self.p.source.get(f, "") for f in ("setup.py", "pyproject.toml")))) or self.p.ignored(mod.replace(".", "/") + ".py")

    def missing(self, d, line, mod, name, firm, b):
        have = set()
        tree = self.p.py.tree(self.p.py.mods[mod])
        for s in ast.walk(tree):
            have |= {getattr(s, "name", None), getattr(s, "id", None), getattr(s, "asname", None)}
        sha = self.p.gone(name)
        self.broken(d, line, f"example uses `{mod}.{name}`, which doesn't exist" + (f", removed in {sha}" if sha else "") + close(name, {h for h in have if isinstance(h, str)}, 0.6),
                    "example", firm, b.text)

    # JavaScript examples
    def js(self, d):
        for b in d.blocks:
            if b.lang not in JS:
                continue
            for m in re.finditer(r"\bimport\s+(type\s+)?([\w$*{][^'\";]*?)\s*from\s*['\"]([^'\"\n]+)['\"]|\b(?:const|let|var)\s+(\{[^}]*\}|[\w$]+)\s*=\s*(?:await\s+import|require)\(\s*['\"]([^'\"\n]+)['\"]\s*\)(?!\s*[.(])", b.text):
                clause, spec = m.group(2) or m.group(4), m.group(3) or m.group(5)
                line = b.line + b.text[:m.start()].count("\n")
                body = re.search(r"\{([^}]*)\}", clause, re.S)
                body = re.sub(r"//.*|/\*.*?\*/", "", body.group(1)) if body else ""
                names = [re.sub(r"^type\s+", "", x.strip()).split(" as ")[0].split(":")[0].split("=")[0].strip() for x in body.split(",")]
                names = [x for x in names if re.fullmatch(r"[A-Za-z_$][\w$]*", x)]
                space = re.search(r"\*\s*as\s+([\w$]+)", clause) or m.group(4) and re.fullmatch(r"([\w$]+)", clause)
                if space:
                    names += dict.fromkeys(re.findall(r"(?<![\w$.])" + re.escape(space.group(1)) + r"\.([A-Za-z_$][\w$]*)", b.text[m.end():]))
                if m.group(2) and re.match(r"[\w$]+\s*(?:,|$)", clause):
                    names.append("default")
                if spec in self.p.npm_names:
                    self.js_package(d, b, line, spec, [x for x in names if x != "default"] if not space else [])
                elif spec.startswith("."):
                    self.js_local(d, b, line, spec, names)

    def js_local(self, d, b, line, spec, names):
        """An example that imports one of the project's own files by path."""
        p, near = self.p, norm(os.path.relpath(d.path.parent, self.p.root))
        f = p.js.find("", spec) or p.js.find(near, spec)
        if not f:
            path = norm(Path(near) / spec) if spec.startswith("..") else norm(spec)
            if path.startswith("..") or (p.root / path).exists():
                return
            full = [path] if JS_FILE.search(path) else [path + e for e in (".ts", ".tsx", ".js", ".mjs", ".jsx")]
            sha = next((x for x in map(p.deleted, full) if x), None)
            if sha or not p.ignored(full[0]) and not {path, *full} & self.made and any(p.in_package(x) for x in full):
                self.tick("JavaScript examples")
                return self.broken(d, line, f"example imports {spec}, which doesn't exist" + (f", deleted in {sha}" if sha else "") + p.suggest(full[0]), "example", bool(sha), b.text)
            return self.add("skipped", d, line, f"imports {spec}, which isn't in the project; it looks like the reader's own file", "example")
        have, sure = p.js.exports(f)
        for name in names:
            self.tick("JavaScript examples")
            if name in have:
                continue
            if name == "default" and not sure:
                continue
            sha = p.gone(name) if name != "default" else None
            what = "has no default export" if name == "default" else f"doesn't export `{name}`"
            if sure or sha:
                self.broken(d, line, f"{f} {what}" + (f", removed in {sha}" if sha else "") + (close(name, have - {"default"}, 0.6) or (f"; it exports {', '.join(sorted(have - {'default'})[:8])}" if have - {"default"} else "")), "example", True, b.text)
            elif not re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", p.source[f]):
                self.broken(d, line, f"example uses `{name}` from {f}, but the name isn't in that file", "example", False, b.text)

    def js_package(self, d, b, line, spec, names):
        """An example that imports the project by its package name."""
        p = self.p
        entries = [e for e in p.entries[spec] if e in p.source]
        if not entries and not (p.root / p.npm_names[spec] / "src").is_dir():
            return self.add("skipped", d, b.line, f"imports from {spec}: its entry file isn't here, so it probably needs building", "example")
        known = [p.js.exports(e) for e in entries]
        have = set().union(*(k[0] for k in known))
        for name in names:
            self.tick("JavaScript examples")
            if name in have:
                continue
            word = re.compile(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])")
            if known and all(k[1] for k in known) and not any(word.search(t) for f, t in p.source.items() if f.endswith(".ts") and ".d." in f):
                sha = p.gone(name)
                self.broken(d, line, f"example imports `{name}` from {spec}, which doesn't export it" + (f", removed in {sha}" if sha else "") + close(name, have, 0.6), "example", True, b.text)
                continue
            if any(word.search(t) for f, t in p.source.items() if not TESTISH.search(f)):
                continue
            sha = p.gone(name)
            if not any(re.search(r"export\s*\*\s*from\s*['\"][^.]", t) for t in p.source.values()):
                self.broken(d, line, f"example imports `{name}` from {spec}, but the name isn't in the code" + (f", removed in {sha}" if sha else ""), "example", bool(sha), b.text)

    def undocumented(self):
        text = "\n".join((self.p.root / f).read_text("utf-8", "replace") for f in self.p.files if f.lower().endswith(PROSE_EXT) and not TESTISH.search("x/" + f.replace("docs/", "")))
        words = set(re.findall(r"\w+", text))
        auto = set(re.findall(r"(?:^:::\s*|automodule::\s*|autofunction::\s*|autoclass::\s*)([\w.]+)", text, re.M))
        out = []
        for n, f, line in self.p.py.public():
            mod = next((m for m, x in self.p.py.mods.items() if x == f), "")
            if n not in words and not any(mod == a or mod.startswith(a + ".") for a in auto):
                out.append(f"{f}:{line}  {n}() is public but no doc mentions it")
        for f, fl in sorted(self.p.flags.items()):
            for x in sorted(fl):
                if x.startswith("--") and not re.search(re.escape(x) + r"(?![\w-])", text):
                    out.append(f"{f}  option {x} isn't mentioned in any doc")
        for name, here in self.p.npm_names.items():
            for e in ("index.js", "index.mjs", "index.ts", "src/index.js", "src/index.ts"):
                f = norm(Path(here) / e)
                t = self.p.source.get(f)
                for m in re.finditer(r"^export\s+(?:async\s+)?(?:function\*?|class|const)\s+([\w$]+)", t or "", re.M):
                    if m.group(1) not in words:
                        out.append(f"{f}:{t[:m.start()].count(chr(10)) + 1}  {m.group(1)} is exported but no doc mentions it")
        return out


def python_pieces(b):
    """(line, source) parts of a Python block, or None if it isn't one."""
    if re.search(r"^\s*>>> ", b.text, re.M):
        out, lines = [], b.text.split("\n")
        i = 0
        while i < len(lines):
            m = re.match(r"\s*>>> ?(.*)", lines[i])
            start = i
            i += 1
            if not m:
                continue
            src = [m.group(1)]
            while i < len(lines) and re.match(r"\s*\.\.\.(?: |$)", lines[i]):
                src.append(re.sub(r"^\s*\.\.\. ?", "", lines[i]))
                i += 1
            out.append((b.line + start, "\n".join(src) + "\n"))
        return out
    if b.lang in PY - {"pycon", "doctest", "python-repl", "ipython"}:
        return [(b.line, b.text + "\n")]
    return None


# ---------------------------------------------------------------- --run

DRIVER = r'''
import ast, contextlib, doctest, io, json, re, signal, sys, traceback
job = json.load(open(sys.argv[1])); out = open(sys.argv[2], "a", buffering=1)
sys.argv = ["example"]
g = {"__name__": "__main__", "__builtins__": __builtins__}
class Slow(BaseException): pass
def ring(*a): raise Slow()
signal.signal(signal.SIGALRM, ring)
class Raw(io.BytesIO):
    def close(self): pass  # an example may close stdout
def attempt(code, i, line, src, want):
    raw = Raw()  # a real text stream over bytes, as sys.stdout is: examples may use sys.stdout.buffer
    buf, r = io.TextIOWrapper(raw, "utf-8", "backslashreplace", newline="\n", write_through=True), {"block": i, "line": line, "src": src, "want": want}
    try:
        with contextlib.redirect_stdout(buf):
            exec(code, g)
    except Slow: raise
    except BaseException as e:
        tb = traceback.extract_tb(e.__traceback__)
        r.update(exc=type(e).__name__, msg=str(e)[:400], here=tb[-1].filename == "<doc>", missing=getattr(e, "name", None) or "")
        if tb and not want:
            r["line"] = line + max([f.lineno for f in tb if f.filename == "<doc>"][-1:] or [1]) - 1 if job["blocks"][i]["kind"] == "python" else line
    try: buf.flush()
    except ValueError: pass
    r["got"] = raw.getvalue().decode("utf-8", "replace")
    out.write(json.dumps(r) + "\n")
    return "exc" not in r
for i, b in enumerate(job["blocks"]):
    signal.alarm(job["timeout"])
    try:
        if b["kind"] == "doctest":
            for ex in doctest.DocTestParser().get_examples(b["code"]):
                if ex.options.get(doctest.SKIP): continue
                try: code = compile(ex.source, "<doc>", "single")
                except SyntaxError as e:
                    out.write(json.dumps({"block": i, "line": b["line"] + ex.lineno, "src": ex.source, "want": ex.want, "got": "", "exc": "SyntaxError", "msg": str(e), "here": True, "missing": ""}) + "\n"); continue
                attempt(code, i, b["line"] + ex.lineno, ex.source, ex.want)
        else:
            lines = b["code"].split("\n")
            for s in ast.parse(b["code"]).body:
                m = re.search(r"#\s*(?:=>|->|\u2192)\s*(.+?)\s*$", lines[s.end_lineno - 1]) if isinstance(s, ast.Expr) else None
                first = min([s.lineno] + [x.lineno for x in getattr(s, "decorator_list", [])])
                if m: code = compile(ast.Interactive([s]), "<doc>", "single")
                else: code = compile(ast.Module([s], []), "<doc>", "exec")
                r = attempt(code, i, b["line"] if not m else b["line"] + first - 1, "\n".join(lines[first-1:s.end_lineno]), m.group(1) if m else "")
                if not r: break
        out.write(json.dumps({"block": i, "end": "ok"}) + "\n")
    except Slow: out.write(json.dumps({"block": i, "end": "slow"}) + "\n")
    except (ValueError, SyntaxError) as e: out.write(json.dumps({"block": i, "end": "unreadable: " + str(e)[:200]}) + "\n")
    finally: signal.alarm(0)
'''
NETWORK = re.compile(r"Connection(?:Refused|Reset|Error)|gaierror|URLError|getaddrinfo|ENOTFOUND|ECONNREFUSED|EAI_AGAIN|Name or service not known|Temporary failure in name|ProxyError|Network is unreachable|[Tt]imed? ?out")
VOLATILE = re.compile(r"\bnow\(|\btoday\(|\btime\(|random|uuid|perf_counter|getpid|__version__|\bid\(|platform|getcwd|\bhash\(|urandom|token_")


def same(want, got):
    if doctest_match(want, got):
        return True
    clean = lambda s: " ".join(re.sub(r"0x[0-9a-fA-F]+", "0x", s).replace("<BLANKLINE>", "").split())
    a, b = clean(want), clean(got)
    if a == b or a.strip("'\"") == b.strip("'\""):
        return True
    try:
        x, y = ast.literal_eval(want.strip()), ast.literal_eval(got.strip())
        return x == y or (isinstance(x, float) or isinstance(y, float)) and abs(x - y) <= 1e-6 * max(1, abs(x), abs(y))
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False


def doctest_match(want, got):
    import doctest
    return doctest.OutputChecker().check_output(want.rstrip("\n") + "\n", got.rstrip("\n") + "\n", doctest.ELLIPSIS | doctest.NORMALIZE_WHITESPACE)


class Runner:
    def __init__(self, checker, timeout, python, safe, tmp):
        self.safe, self.named = safe, set()
        self.c, self.p, self.timeout = checker, checker.p, timeout
        self.tmp = tmp
        self.ran, self.notes = 0, []
        venv = next((v for v in (self.p.root / ".venv/bin/python", self.p.root / "venv/bin/python") if v.exists()), None)
        self.python = python or (str(venv) if venv else sys.executable)
        self.node = shutil.which("node")
        self.copy()

    def copy(self):
        secret = re.compile(r"\.(?:pem|key|p12|pfx)$|^id_(?:rsa|ed25519)|^\.(?:npmrc|pypirc|netrc)$|^credentials")
        root = self.p.root
        files = [e for e in self.safe.survey() if e[0] == "deps" or not secret.search(os.path.basename(e[1]))]
        self.safe.check_size([(files, 1)])
        self.root = self.tmp / "work" / root.name
        self.safe.copy(self.root, files)
        home, self.bin = self.tmp / "home", self.tmp / "bin"
        home.mkdir()
        self.bin.mkdir()
        for name in ("python", "python3"):
            self.shim(name, f'exec {shlex.quote(self.python)} "$@"')
        for name, e in self.p.entry.items():
            if e[0] == "python":
                code = f"import sys, functools; from importlib import import_module as i; sys.argv[0] = {name!r}; sys.exit(functools.reduce(getattr, {e[2].split('.')!r}, i({e[1]!r}))())"
                self.shim(name, f'exec {shlex.quote(self.python)} -c {shlex.quote(code)} "$@"')
            elif self.node:
                self.shim(name, f'exec node {shlex.quote(str(self.root / e[1]))} "$@"')
        (self.tmp / "tmp").mkdir()
        env = {k: v for k, v in self.safe.env(self.root).items() if not k.startswith("XDG_")}
        dead = "http://127.0.0.1:9"
        env.update({k: dead for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")})
        env.update(HOME=str(home), TMPDIR=str(self.tmp / "tmp"), PWD=str(self.root), PYTHONDONTWRITEBYTECODE="1", PYTHONUSERBASE=site.getuserbase() or "", PYTHONIOENCODING="utf-8",
                   PATH=f"{self.bin}{os.pathsep}{env.get('PATH', os.defpath)}")
        self.env = env
        modules = self.root / "node_modules"
        if self.p.npm_names and modules.is_symlink():  # the real folder; make one here, so that nothing is added to it
            real = Path(os.path.realpath(modules))
            modules.unlink()
            for p in real.iterdir():
                for x in (p.iterdir() if p.name.startswith("@") else [p]):
                    to = modules / x.relative_to(real)
                    to.parent.mkdir(parents=True, exist_ok=True)
                    to.symlink_to(x.resolve())
        for name, here in self.p.npm_names.items():
            link = modules / name
            if re.fullmatch(r"(@[\w.-]+/)?[\w.-]+", name) and ".." not in name and self.safe.under(os.path.realpath(self.root / here), str(self.root)) and not os.path.lexists(link):
                self.safe.target(self.root, link.relative_to(self.root)).parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(self.root / here, target_is_directory=True)

    def shim(self, name, body):
        if re.fullmatch(r"[\w.-]+", name):
            f = self.bin / name
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)

    def exec(self, cmd, timeout, **env):
        self.blocked = []
        code, out, err = self.safe.run(cmd, self.root, {**self.env, **env}, timeout, merge=False)
        self.block(out, err)
        return code, out, err

    def block(self, *texts):
        """Remember left-out variables that the output names: a failure then says nothing about the docs."""
        self.blocked = sorted({*self.blocked, *self.safe.missing(*texts)})
        self.named.update(self.blocked)

    def skip(self, d, line, why):
        self.c.add("skipped", d, line, f"block not run: {why}", "run")

    def tell(self, kind, d, line, msg):
        """Report a failed run, unless a static check already explains that line."""
        if self.blocked:
            kind, msg = "skipped", msg + f" ({', '.join(self.blocked)} was left out; pass a test value with --env {self.blocked[0]}=test)"
        if not any(x["kind"] == "wrong" and x["file"] == d.rel and x["line"] == line for x in self.c.found):
            self.c.add(kind, d, line, msg.replace(str(self.root) + "/", ""), "run")

    def run(self):
        for d in self.c.docs:
            if d.history:
                continue
            py, js_seen = [], ""
            for b in d.blocks:
                text = b.text
                is_py = python_pieces(b) is not None
                kind = "py" if is_py else "js" if b.lang in ("js", "javascript", "mjs", "cjs", "node") else "sh" if b.lang in SHELL else None
                if b.lang in JS and not kind:
                    self.skip(d, b.line, f"{b.lang} needs a build step")
                if not kind or not text.strip():
                    continue
                code = "\n".join(s for _, s in python_pieces(b)) if is_py else text
                why = (unsafe(code) if kind != "sh" else None) or ("marked as not runnable" if re.search(r"no[-_]?run|\bignore\b|skip", b.info) else None)
                if not why and d.stale(b.line - 1, text if kind != "sh" else ""):
                    why = "the text around it talks about old versions"
                if not why and kind == "js" and PLACE_CODE.search(code):
                    why = "contains a placeholder"
                if not why and kind == "py" and ">>>" not in text:
                    why = "contains a placeholder" if re.search(r"path/to/|\byour[-_]\w+|<[\w -]+>|[(,]\s*\.\.\.\s*[,)]", code) else None
                keep = None
                if kind == "sh" and not why:
                    keep, why = self.shell_lines(d, b)
                if why:
                    self.skip(d, b.line, why)
                    if is_py:
                        py.append((b, True))
                elif kind == "py":
                    py.append((b, False))
                elif kind == "js":
                    self.js(d, b, js_seen)
                else:
                    self.shell(d, b, keep)
                js_seen += text if kind == "js" else ""
            self.python_doc(d, py)

    def shell_lines(self, d, b):
        """(script to run, None) or (None, why not). Risky lines are left out when the rest doesn't need them."""
        rows = {}
        for n, w, raw in commands(b):
            rows.setdefault(n, (raw, []))[1].append(w)
        if not rows:
            return None, "no command found in it"
        whole = "\n".join(raw for raw, _ in rows.values())
        linked = re.search(r"<<|\(\)|^\s*set\s+-|(?:^|[;&|]\s*)(?:if|for|while|until|case|function|then|do|else|fi|done|esac|\{)(?:\s|$)", whole, re.M)
        risks = {n: self.shell_risk(raw, cmds) for n, (raw, cmds) in rows.items()}
        first = next((why for why in risks.values() if why), None)
        if not first:
            return whole if self.prompted(b) else b.text, None
        if linked or all(risks.values()):
            return None, first
        keep, out, lost, stuck = [], [], set(), False
        for n, (raw, cmds) in rows.items():
            uses = {x.strip("./") for w in cmds for x in w[1:] if not x.startswith("-") and x.strip("./")}
            why = risks[n]
            moves = any(w[0] in ("cd", "pushd") for w in cmds)
            if not why and (stuck or uses & lost or moves and out):
                why = "it may need a line that was skipped"
            if why:
                out.append((n, why))
                lost |= uses
                stuck |= any(w[0] in ("cd", "pushd", "export", "source", ".", "alias") or re.fullmatch(r"\w+=.*", w[0]) for w in cmds)
            else:
                keep.append(raw)
        if not keep:
            return None, first
        for n, why in out:
            self.c.add("skipped", d, n, f"line not run: {why}", "run")
        return "\n".join(keep), None

    @staticmethod
    def prompted(b):
        return re.search(r"^\s*(?:\([\w.-]+\)\s*)?[$%❯] ", b.text, re.M)

    def shell_risk(self, text, cmds):
        """Only commands known to be harmless, or the project's own, are run."""
        why = unsafe(text) or ("contains a placeholder" if PLACE_CODE.search(text) else None)
        if why:
            return why
        if re.search(r"\$\(|(?<!\\)`|<\(|\beval\b", text):
            return "runs a command inside a command"
        if re.search(r"(?:^|[\s=>])(?:/(?!dev/null)|~|\.\.(?:/|\s|$))|\$\{?HOME", text, re.M):
            return "uses a path outside the project"
        for w in cmds:
            while w and re.fullmatch(r"[A-Za-z_]\w*=.*", w[0]):
                w = w[1:]
            if not w:
                continue
            tool, f = w[0], None
            if tool in SAFE_CMDS:
                continue
            if tool in self.p.clis:
                continue
            if tool in ("python", "python3"):
                if w[1:2] == ["-m"] and len(w) > 2 and (w[2].split(".")[0] in self.p.py.tops or w[2] in ("json.tool", "calendar")) or w[1:2] in (["-c"], ["--version"]):
                    continue
                f = w[1] if len(w) > 1 else None
            elif tool in ("bash", "sh", "node"):
                f = w[1] if len(w) > 1 else None
            elif "/" in tool:
                f = tool
            elif tool in ("npm", "yarn", "pnpm", "make", "just"):
                return f"`{tool}` can run anything; run it yourself if it's safe"
            if not f or not (self.p.root / f).is_file():
                return f"`{tool}` isn't on the list of commands this script will run"
            why = unsafe(self.p.source.get(norm(f), "sudo"))
            if why:
                return f"{f} {why}"
        return None

    def python_doc(self, d, items):
        blocks = [(b, s) for b, s in items]
        live = [b for b, s in blocks if not s]
        if not live:
            return
        first = self.py_once(live, "0")
        second = None
        ends = {r["block"]: r["end"] for r in first if "end" in r}
        dead_from = next((i for i in range(len(live)) if i not in ends), len(live))
        hidden = any(s for _, s in blocks)
        for i, b in enumerate(live):
            if i > dead_from:
                self.skip(d, b.line, "an earlier example ended the process")
                continue
            if ends.get(i) == "slow" or i not in ends:
                self.skip(d, b.line, f"didn't finish in {self.timeout}s; a server, a prompt or a hang" if ends.get(i) == "slow" else "the example ended the process")
            elif ends[i].startswith("unreadable"):
                self.c.add("check", d, b.line, "example couldn't be read: " + ends[i][12:], "run")
                continue
            self.ran += ends.get(i) == "ok"
            failed = False
            for r in (r for r in first if r["block"] == i and "end" not in r):
                self.c.tick("example runs")
                verdict = self.judge(r, failed, hidden, ">>>" not in b.text)
                failed |= "exc" in r and bool(verdict)
                if not verdict:
                    continue
                kind, msg = verdict
                if kind == "wrong" and "exc" not in r:
                    if second is None:
                        second = {(x["block"], x["line"]): x.get("got") for x in self.py_once(live, "1") if "end" not in x}
                    if second.get((i, r["line"])) != r["got"]:
                        kind, msg = "skipped", "output changes from run to run: `" + r["src"].strip()[:60] + "`"
                self.tell(kind, d, r["line"], msg)

    def py_once(self, live, seed):
        job, out = self.tmp / "job.json", self.tmp / "out.jsonl"
        out.write_text("")
        job.write_text(json.dumps({"timeout": self.timeout, "blocks": [{"line": b.line, "code": b.text + "\n", "kind": "doctest" if ">>> " in b.text else "python"} for b in live]}))
        driver = self.tmp / "driver" / "docs_check_driver.py"
        driver.parent.mkdir(exist_ok=True)
        driver.write_text(DRIVER)
        self.exec([self.python, str(driver), str(job), str(out)], self.timeout * len(live) + 10, PYTHONHASHSEED=seed)
        rows = []
        for l in out.read_text("utf-8").splitlines():
            try:
                rows.append(json.loads(l))
            except ValueError:
                pass
        self.block(*(str(r.get(k, "")) for r in rows for k in ("got", "msg")))
        return rows

    def judge(self, r, failed, hidden, fragment):
        src, want, got = r["src"].strip().replace("\n", " ")[:70], r["want"], r["got"]
        if "exc" not in r:
            if not want.strip() or same(want, got):
                return None
            shown = f"`{src}` gives {got.strip()[:80]!r}, the docs say {want.strip()[:80]!r}"
            if not got.strip():
                return "check", f"`{src}` prints nothing, the docs show {want.strip()[:80]!r}"
            if failed:
                return "skipped", f"`{src}` follows a failed example"
            return ("check" if VOLATILE.search(r["src"]) or "..." in want else "wrong"), shown
        exc, msg = r["exc"], r["msg"].split("\n")[0][:160]
        if re.search(r"^(?:[\w.]+\.)?" + re.escape(exc) + r"\b", want, re.M) or (exc in want and "Traceback" in want):
            return None
        if want.strip() == "" and re.search(r"#.*\b(raises?|errors?|fails?|throws?)\b", r["src"], re.I):
            return None
        said = f"`{src}` raises {exc}: {msg}"
        if failed:
            return "skipped", f"`{src}` follows a failed example"
        if PLACE_PATH.search(r["src"]):
            return "skipped", f"`{src}` contains a placeholder"
        if exc in ("SystemExit", "EOFError") or NETWORK.search(exc + msg):
            return "skipped", said + {"SystemExit": " (it ends the program)", "EOFError": " (it waits for input)"}.get(exc, " (it needs the network)")
        if exc == "ModuleNotFoundError":
            top = r["missing"].split(".")[0]
            return ("wrong", said) if top in self.p.py.tops and r["here"] and self.p.py.tops[top] else ("skipped", said + " (not installed here)")
        if exc == "NameError":
            if fragment:
                return "skipped", said + " (looks like a fragment)"
            return ("skipped", said + " (an earlier block wasn't run)") if hidden else ("check", said + "; the docs never define it")
        if exc == "SyntaxError":
            return "check", said
        own = any(re.search(r"\b" + re.escape(t) + r"\b", r["msg"]) for t in self.p.py.tops)
        if r["here"] and (exc in ("ImportError", "AttributeError") and own or exc == "TypeError" and re.search(r"\w\(\) (?:got an unexpected|missing|takes)", r["msg"]) and self.defined(r["msg"])):
            return "wrong", said
        if want.strip() and exc not in ("FileNotFoundError", "KeyError", "PermissionError", "ImportError"):
            return "wrong", said + f", the docs say {want.strip()[:60]!r}"
        return "check", said

    def defined(self, msg):
        name = re.search(r"([\w.]+)\(\)", msg).group(1).split(".")
        return any(re.search(r"\b(?:def|class)\s+" + re.escape(name[0]) + r"\b", t) for f, t in self.p.source.items() if f.endswith(".py"))

    def js(self, d, b, earlier):
        if not self.node:
            return self.skip(d, b.line, "node isn't installed")
        text = b.text
        esm = re.search(r"^\s*(?:import\s[^(]|export\s)|^\s*(?:const .*= )?await\s", text, re.M)
        if esm and re.search(r"\brequire\(", text):
            return self.skip(d, b.line, "mixes import and require")
        f = self.root / f"docs_check_example.{'mjs' if esm else 'cjs'}"
        f.write_text(text)
        code, _, err = self.exec([self.node, str(f)], self.timeout)
        f.unlink()
        if code is None:
            return self.skip(d, b.line, f"didn't finish in {self.timeout}s; a server or a hang")
        m = re.search(r"^(?:Uncaught )?(\w*Error)(?: \[\w+\])?: (.*)$", err, re.M)
        line = re.search(r"docs_check_example\.[mc]js:(\d+)", err)
        at = b.line + int(line.group(1)) - 1 if line else b.line
        said = f"example fails with {m.group(1)}: {m.group(2)[:140]}" if m else f"example exits with {code}"
        said = said.replace(str(self.root) + "/", "")
        if code and NETWORK.search(said):
            return self.skip(d, at, said)
        if code and re.search(r"Cannot find (?:module|package)|ERR_MODULE_NOT_FOUND", err):
            return self.skip(d, at, said + " (not installed or not built)")
        if code == 0:
            self.ran += 1
            self.c.tick("example runs")
            return
        own = {n for m2 in re.finditer(r"import\s+([^'\"]+?)\s+from\s*['\"]([^'\"]+)|(?:const|let|var)\s+([^=]+?)\s*=\s*require\(['\"]([^'\"]+)", text)
               if (m2.group(2) or m2.group(4)) in self.p.npm_names for n in re.findall(r"[\w$]+", m2.group(1) or m2.group(3))}
        name = m and re.match(r"(?:\(0 , )?([\w$]+)(?:\.[\w$]+)?\)? is not (?:a function|a constructor)", m.group(2))
        if m and m.group(1) == "ReferenceError":
            who = m.group(2).split()[0]
            if who in ("document", "window", "navigator", "localStorage", "location", "alert") or re.search(r"\b" + re.escape(who) + r"\b", earlier):
                return self.skip(d, at, said + " (needs a browser or an earlier block)")
            return self.skip(d, at, said + " (looks like a fragment)")
        if m and m.group(1) == "SyntaxError" and "does not provide an export named" not in m.group(2):
            return self.skip(d, at, said + " (looks like a fragment)")
        sure = bool(m and ("does not provide an export named" in m.group(2) and any(n in m.group(2) for n in self.p.npm_names) or name and name.group(1) in own))
        self.ran += 1
        self.c.tick("example runs")
        self.tell("wrong" if sure else "check", d, at, said)

    def shell(self, d, b, script):
        code, out, err = self.exec(["bash", "-e", "-c", script], self.timeout)
        if code is None:
            return self.skip(d, b.line, f"didn't finish in {self.timeout}s; a server, a prompt or a hang")
        tail = ((err or out).strip().split("\n") or [""])[-1][:160]
        if code and (NETWORK.search(err) or re.search(r"No module named|Cannot find module|command not found", err)):
            return self.skip(d, b.line, f"couldn't run here: {tail}")
        self.ran += 1
        self.c.tick("example runs")
        if code:
            sure = re.search(r"unrecognized arguments|invalid choice|[Nn]o such option|unknown option|No such command", err)
            self.tell("wrong" if sure else "check", d, b.line, f"commands exit with {code}: {tail}")


PLACE_CODE = re.compile(r"<[\w -]+>|(?<!\.)\.\.\.(?=\s|$|\))|…|\byour[-_]\w+|path/to/")
PLACE_PATH = re.compile(r"path/to|your[-_ ]|\bfoo\b|xx_XX|<[\w -]+>|\.\.\.", re.I)


# ---------------------------------------------------------------- main

def pick(project, given):
    if given:
        out = []
        for g in given:
            p = Path(g) if Path(g).is_absolute() or Path(g).exists() else project.root / g
            if p.is_dir():
                out += [q for q in sorted(p.rglob("*")) if q.suffix.lower() in DOC_EXT and not set(q.relative_to(p).parts) & PRUNE]
            elif p.is_file():
                if p.suffix.lower() not in DOC_EXT:
                    stop(f"{g} isn't a Markdown file")
                out.append(p)
            else:
                stop(f"no such file: {g}")
        out = [q.resolve() for q in out]
        for q in out:
            if project.root not in q.parents:
                stop(f"{q} is outside {project.root}; set --root")
        return list(dict.fromkeys(out))
    return [project.root / f for f in project.files if f.lower().endswith(DOC_EXT) and not NOT_DOCS.search(f) and not set(f.split("/")[:-1]) & PRUNE]


def stop(msg):
    print(f"could not check: {msg}", file=sys.stderr)
    sys.exit(2)


def show(title, rows, limit):
    if rows:
        print(f"\n{title}")
        for r in rows[:limit]:
            print("  " + (r if isinstance(r, str) else f"{r['file']}:{r['line']}  {r['message']}"))
        if len(rows) > limit:
            print(f"  and {len(rows) - limit} more (--all shows them)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("docs", nargs="*", help="Markdown files or folders (default: every doc in the project, except tests and templates)")
    ap.add_argument("--root", default=".", help="project folder (default: current folder)")
    ap.add_argument("--run", action="store_true", help="also run Python, JavaScript and shell blocks in a temporary copy; risky blocks are skipped and listed")
    ap.add_argument("--timeout", type=int, default=20, help="seconds per block with --run (default 20)")
    ap.add_argument("--python", help="Python to run examples with (default: the project's .venv, else this one)")
    ap.add_argument("--all", action="store_true", help="show every skipped item and note")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    Safety.options(ap)
    a = ap.parse_args()
    root = Path(a.root).resolve()
    if not root.is_dir():
        stop(f"no such folder: {a.root}")
    if a.timeout < 1:
        stop("--timeout must be at least 1")
    python = a.python and shutil.which(a.python)
    if a.python and not python:
        stop(f"no such Python: {a.python}")
    project = Project(root)
    docs = [Doc(p, norm(p.relative_to(root))) for p in pick(project, a.docs)]
    if not docs:
        stop("no Markdown docs found")
    c = Checker(project, docs)
    c.run()
    ran, notes, named = None, [], []
    if a.run:
        safe = Safety(root, a, stop)
        try:
            with safe.temp("docs-check-") as tmp:
                r = Runner(c, a.timeout, os.path.abspath(python) if python else None, safe, tmp)
                r.run()
                ran, notes, named = r.ran, r.notes, sorted(r.named)
        except (OSError, shutil.Error) as e:
            stop(f"--run failed: {str(e)[:300]}")
    if not c.checked:
        stop(f"found nothing checkable in {len(docs)} doc(s): no local links, project commands or examples" + ("" if a.run else ". --run may still be able to run code blocks"))
    order = lambda x: (x["file"], x["line"])
    wrong, check, skipped = (sorted((x for x in c.found if x["kind"] == k), key=order) for k in ("wrong", "check", "skipped"))
    extra = c.undocumented()
    runnable = sum(python_pieces(b) is not None or b.lang in JS | SHELL for d in docs for b in d.blocks)
    if a.json:
        print(json.dumps({"docs": [d.rel for d in docs], "checked": c.checked, "checked_by_kind": c.kinds, "blocks": runnable, "blocks_run": ran, "wrong": wrong, "check": check, "skipped": skipped, "undocumented": extra, "notes": notes, "left_out": named}, indent=1))
        sys.exit(1 if wrong else 2 if named else 0)
    limit = 10**9 if a.all else 15
    show("WRONG", wrong, 10**9)
    show("CHECK THIS (may be fine)", check, 10**9)
    blocks = [x for x in skipped if x["topic"] == "run"]
    show("SKIPPED", blocks, 10**9)
    show("SKIPPED (static)", [x for x in skipped if x["topic"] != "run"], limit)
    show("LOW PRIORITY: in the code, not in the docs", extra, limit)
    for n in notes:
        print(f"note: {n}")
    print(f"\n{len(docs)} doc(s), {c.checked} checks: {len(wrong)} wrong, {len(check)} to check, {len(skipped)} skipped.")
    print("Checked: " + ", ".join(f"{v} {k}" for k, v in c.kinds.items() if v) + ".")
    none = [k for k, v in c.kinds.items() if not v and (a.run or k != "example runs")]
    if none:
        print("Nothing to compare for: " + ", ".join(none) + ". If the docs mention any, check them by hand.")
    if ran is None:
        print(f"{runnable} code block(s) were read but not run. Use --run to run them in a temporary copy.")
    else:
        print(f"{ran} of {runnable} code block(s) ran.")
    if named and not wrong:
        print(f"COULD NOT CHECK every example: {', '.join(named)} was left out. Pass a test value, such as --env {named[0]}=test.")
    elif not wrong:
        print("Nothing wrong found. Prose claims and the order of steps were not checked.")
    sys.exit(1 if wrong else 2 if named else 0)


if __name__ == "__main__":
    try:
        try:
            main()
        finally:
            sys.stdout.flush()
    except BrokenPipeError:  # the reader closed early, as `head` does
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(2)
    except Exception as e:  # a crash must not look like exit 1, "something is wrong"
        stop(f"this script failed: {type(e).__name__}: {e}")
