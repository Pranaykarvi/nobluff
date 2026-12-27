#!/usr/bin/env python3
"""Check whether this project can move one package from version A to version B.

Finds where the project uses the package, compares the names it uses in both versions, runs
the same calls on both, and can run the project's tests on both. Python and npm packages.
Standard library only. Both versions are unpacked in temp folders; the project is not changed.

--old and --new each take one of:
  installed           the copy the project has now
  PATH                an unpacked package folder, .whl, .tar.gz, .tgz or .zip
  git:REPO@TAG        a tag or commit in a local git repo (git:REPO@TAG:packages/x for a subfolder)
  1.2.3               a published version, downloaded to a temp folder with its missing dependencies; only with --fetch

Exit codes: 0 no problem found in what was run, 1 problem found, 2 could not check.
This imports and runs code from both versions. Use a container for a package you do not trust."""
import ast
import configparser
import io
import json
import tarfile
import traceback
import zipfile
from pathlib import PurePosixPath

try:
    import tomllib
except ImportError:
    tomllib = None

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

SKIP = {".git", ".hg", ".nobluff", "__pycache__", "node_modules", ".venv", "venv", "env", ".tox", ".nox", "site-packages",
        ".mypy_cache", ".pytest_cache", ".ruff_cache", ".next", ".eggs"}
BUILT = {"dist", "build", "coverage", "out"}
NOT_PACKAGE = {"tests", "test", "docs", "doc", "examples", "example", "benchmarks", "scripts", "tools", "build", "dist"}
JS = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte")
# Calls that may write, delete, send or start something are listed, not run.
RISKY = {"delete", "remove", "rm", "rmtree", "rmdir", "unlink", "trash", "send", "post", "put", "patch", "write", "save", "dump", "upload",
         "download", "run", "exec", "execute", "system", "spawn", "popen", "kill", "call", "publish", "connect", "open", "move", "rename",
         "install", "uninstall", "drop", "truncate", "commit", "push", "pay", "charge", "refund", "launch", "shell", "urlopen", "request",
         "fetch", "mkdir", "makedirs", "chmod", "chown", "copy", "exit", "quit", "main", "serve", "listen", "start", "stop", "shutdown"}
SETTER = re.compile(r"(?i)^(activate|set_?locale|set_?lang(uage)?|use_?locale|change_?language|locale|lang)$")
LANG_KEY = re.compile(r"(?i)^(locale|lang|language|locale_?name|lang_?code)$")
LANGS = ["en", "de", "fr", "es", "pt", "it", "nl", "ru", "pl", "ar", "hi", "ja", "tr"]


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


def norm(n):
    return re.sub(r"[-_.]+", "-", n).lower()


def run(cmd, cwd, env=None, timeout=60, out=None):
    """(exit code or None on timeout, stdout, stderr). A string runs in a shell. out is a file that takes stdout instead."""
    code, o, e = Safety.run(Safety, cmd, cwd, dict(os.environ) if env is None else env, timeout, merge=False)
    if out:
        out.write_text(o, encoding="utf-8")
    return code, o, o + e if code == 127 and not e else e


def text_of(p):
    try:
        return p.read_text("utf-8", "replace")
    except OSError:
        return ""


def walk(root):
    for d, dirs, files in os.walk(str(root)):
        dirs[:] = sorted(x for x in dirs if x not in SKIP and not (x in BUILT and Path(d) == root)
                         and not (Path(d) / x / "pyvenv.cfg").exists() and not Path(d, x).is_symlink())
        for f in sorted(files):
            if os.path.isfile(os.path.join(d, f)):  # not a pipe, which would hang, or a broken link
                yield Path(d) / f


# ---------------------------------------------------------------- versions of numbers

def release(v):
    m = re.match(r"\s*[vV=]*\s*(\d+(?:\.\d+)*)", v or "")
    t = tuple(int(x) for x in m.group(1).split(".")) if m else ()
    while t and t[-1] == 0:
        t = t[:-1]
    return t


def floor(spec, node=False):
    """Lowest version a range accepts, or None when it has no plain lower limit."""
    lows = []
    for part in re.split(r"\|\|", spec or ""):
        part = part.replace(".x", "").replace(".*", "")
        m = re.findall(r"(>=|>|==|~=|\^|~|=)?\s*v?(\d+(?:\.\d+)*)", re.sub(r"(<=?|!=)\s*v?[\d.]+", "", part))
        got = [release(v) for op, v in m if op or node]
        if not got:
            return None
        lows.append(max(got))
    return min(lows) if lows else None


def fits(version, spec):
    """True, False, or None when it can't be told."""
    v = release(version)
    if not v or re.search(r"(a|b|rc|dev)\d", version):
        return None
    for part in filter(None, (s.strip() for s in spec.split(","))):
        m = re.match(r"(===|==|!=|<=|>=|~=|<|>)\s*([\w.*+!]+)$", part)
        if not m:
            return None
        op, w = m.groups()
        x = release(w)
        if w.endswith(".*"):
            n = [int(i) for i in w[:-2].split(".") if i.isdigit()]
            same = list(v + (0,) * (len(n) - len(v)))[:len(n)] == n
            ok = same if op == "==" else not same
        elif op == "~=":
            n = [int(i) for i in re.match(r"[\d.]*\d", w).group().split(".")][:-1]
            ok = v >= x and list(v + (0,) * (len(n) - len(v)))[:len(n)] == n
        else:
            ok = {"==": v == x, "===": v == x, "!=": v != x, "<=": v <= x, ">=": v >= x, "<": v < x, ">": v > x}[op]
        if not ok:
            return False
    return True


def npm_fits(version, spec):
    """True, False, or None when the npm range is not a plain one."""
    if "-" in version or not release(version):
        return None
    full = lambda x: tuple((list(x) + [0, 0, 0])[:3])
    v, answers = full(release(version)), []
    for part in (spec or "*").split("||"):
        part = re.sub(r"(>=|<=|[<>=^~])\s+", r"\1", part.strip())
        ok = True
        for c in part.split() or ["*"]:
            m = re.fullmatch(r"(>=|<=|[<>=^~])?v?(\d+|[x*])(?:\.(\d+|[x*]))?(?:\.(\d+|[x*]))?", c, re.I)
            if not m:
                return None
            n = []
            for x in m.groups()[1:]:
                if not x or not x.isdigit():
                    break
                n.append(int(x))
            op, low = m.group(1) or "", full(n)
            if not n:
                continue
            if op == "^":
                i = next((i for i, x in enumerate(n) if x), len(n) - 1)
            else:
                i = min(len(n) - 1, 1) if op == "~" else len(n) - 1
            top = full(n[:i] + [n[i] + 1])
            ok = ok and {"": low <= v < top, "=": low <= v < top, "^": low <= v < top, "~": low <= v < top, ">=": v >= low, "<": v < low,
                         ">": v >= top if len(n) < 3 else v > low, "<=": v < top if len(n) < 3 else v <= low}[op]
        answers.append(ok)
    return any(answers)


def requirement(line):
    """(normal name, extras, version range, marker) from one requirement line."""
    m = re.match(r"\s*([A-Za-z0-9][\w.-]*)\s*(?:\[([^\]]*)\])?\s*\(?([^;)#@]*)\)?[^;#]*(?:;\s*([^#]*))?", line)
    if not m:
        return None
    return norm(m.group(1)), {norm(x.strip()) for x in (m.group(2) or "").split(",") if x.strip()}, re.sub(r"\s+", "", m.group(3)), (m.group(4) or "").strip()


# ---------------------------------------------------------------- getting both versions

def safe_name(n):
    p = PurePosixPath(n.replace("\\", "/"))
    return not (p.is_absolute() or ".." in p.parts or re.match(r"[A-Za-z]:", n))


def unpack(archive, dst):
    """Regular files only. Links and paths that leave the folder are refused or skipped."""
    dst.mkdir(parents=True)

    def put(name, data, mode=0o644):
        if not safe_name(name):
            fail(f"{archive}: unsafe path inside the archive: {name}")
        f = dst / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        f.chmod(0o755 if mode & 0o100 else 0o644)
    try:
        if isinstance(archive, (str, Path)) and str(archive).endswith((".whl", ".zip")):
            with zipfile.ZipFile(str(archive)) as z:
                for i in z.infolist():
                    if not i.is_dir():
                        put(i.filename, z.read(i))
        else:
            with (tarfile.open(str(archive)) if isinstance(archive, (str, Path)) else tarfile.open(fileobj=archive)) as t:
                for m in t:
                    if m.isfile():
                        put(m.name, t.extractfile(m).read(), m.mode)
    except (tarfile.TarError, zipfile.BadZipFile, EOFError, OSError) as e:
        fail(f"could not unpack {archive}: {e}")
    kids = list(dst.iterdir())
    return kids[0] if len(kids) == 1 and kids[0].is_dir() and not (kids[0] / "__init__.py").exists() and not str(archive).endswith(".whl") else dst


FIND = r"""
import importlib.metadata as m, json, os, sys
name, out = sys.argv[1], {"version": None, "files": [], "all": {}}
for d in m.distributions():
    try: out["all"].setdefault(d.metadata["Name"], d.version)
    except Exception: pass
try:
    d = m.distribution(name)
    out["version"] = d.version
    out["base"] = str(d.locate_file(""))
    out["files"] = [str(f) for f in d.files or [] if not str(f).startswith("..") and "__pycache__" not in str(f)]
except m.PackageNotFoundError: pass
print(json.dumps(out))
"""


class Env:
    """The Python the project runs on."""

    def __init__(self, project, python, scratch):
        found = [project / v / "bin" / "python" for v in (".venv", "venv")]
        self.python = python or next((str(p) for p in found if p.exists()), sys.executable)
        self.scratch = scratch
        code, out, err = run([self.python, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"], scratch)
        if code:
            fail(f"can't run {self.python}: {err.strip()[-200:]}")
        self.version = out.strip()

    def installed(self, name):
        if not hasattr(self, "info"):
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            code, out, err = run([self.python, "-c", FIND, name], self.scratch, env)
            self.info = json.loads(out) if code == 0 else {"version": None, "files": [], "all": {}}
        return self.info


def copy_tree(src, dst, skip):
    """Copy a package folder, without pipes and links that lead out of it."""
    home = os.path.realpath(src)

    def leave(d, names):
        out = []
        for n in names:
            p = os.path.join(d, n)
            leads_out = os.path.islink(p) and (os.path.isabs(os.readlink(p)) or not Safety.under(os.path.realpath(p), home))
            if n in skip or leads_out or not (os.path.islink(p) or os.path.isfile(p) or os.path.isdir(p)) or os.path.exists(os.path.join(p, "pyvenv.cfg")):
                out.append(n)
        return out
    shutil.copytree(str(src), str(dst), symlinks=True, ignore=leave)


def get(spec, a, env, dst):
    """Put one version under dst and return its folder."""
    dst.mkdir()
    if spec == "installed":
        if a.eco == "npm":
            for d in [a.project, *a.project.parents]:
                p = d / "node_modules" / a.package
                if (p / "package.json").exists():
                    copy_tree(p.resolve(), dst / "pkg", {".git", ".cache"})
                    return dst / "pkg"
            fail(f"{a.package} is not in the project's node_modules; give a folder, tarball, git tag or version instead of 'installed'")
        info = env.installed(a.package)
        files = [f for f in info["files"] if not f.endswith(".pth")]
        if not info["version"]:
            fail(f"{a.package} is not installed for {env.python}; choose another with --python, or give a wheel, folder or git tag")
        if not any(f.endswith((".py", ".so", ".pyd")) and "/" in f or f.endswith(".py") for f in files):
            fail(f"{a.package} {info['version']} is installed as a link to source (editable), so there is no copy to take; use git:REPO@TAG or a folder")
        for f in files:
            s, d = Path(info["base"]) / f, dst / "pkg" / f
            if s.is_file():
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(str(s), str(d))
        return dst / "pkg"
    if spec.startswith("git:"):
        repo, _, ref = spec[4:].rpartition("@")
        if not repo or not ref or ref.startswith("-"):
            fail(f"write a git version as git:REPO@TAG, not {spec}")
        try:
            r = subprocess.run(["git", "-C", os.path.expanduser(repo), "archive", ref], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            fail(f"git: {e}")
        if r.returncode:
            fail(f"{spec}: {r.stderr.decode('utf-8', 'replace').strip()}")
        unpack(io.BytesIO(r.stdout), dst / "pkg")
        return dst / "pkg"
    p = Path(os.path.expanduser(spec))
    if p.is_dir():
        copy_tree(p, dst / "pkg", {".git", "__pycache__", ".venv", "venv", ".tox"})
        return dst / "pkg"
    if p.is_file():
        if not p.name.endswith((".whl", ".zip", ".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz")):
            fail(f"{p} is not a wheel, sdist, tarball or zip")
        return unpack(p, dst / "pkg")
    if not re.fullmatch(r"v?\d[\w.+!-]*", spec):
        fail(f"no such file or folder: {spec}")
    if not a.fetch:
        fail(f"{spec} looks like a published version. Add --fetch to download it to a temp folder, or give a local file, folder or git:REPO@TAG")
    drop = dst / "download"
    drop.mkdir()
    if a.eco == "npm":
        cmd = ["npm", "pack", f"{a.package}@{spec}", "--ignore-scripts", "--silent", "--pack-destination", str(drop)]
    else:
        # Wheels only: pip runs an sdist's build code even for a download.
        cmd = [env.python, "-m", "pip", "download", "--no-deps", "--only-binary", ":all:", "--no-input", "--disable-pip-version-check", "-q", "-d", str(drop), f"{a.package}=={spec}"]
    code, out, err = run(cmd, drop, timeout=180)
    got = [f for f in drop.iterdir() if f.is_file()]
    if code or len(got) != 1:
        why = (err.strip() or out.strip() or "no file was downloaded")[-600:]
        fail(f"could not download {a.package} {spec}: {why}" + ("" if a.eco == "npm" else "\nOnly wheels are downloaded. For a version with no wheel, get the sdist yourself and pass its path."))
    return unpack(got[0], dst / "pkg")


def toml_bits(text):
    """(project table, whole table). A small fallback reads the few keys needed on Python before 3.11."""
    if tomllib:
        try:
            d = tomllib.loads(text)
            return d.get("project") or {}, d
        except ValueError:
            return {}, {}
    body = re.search(r"(?ms)^\[project\]\s*$(.*?)(?=^\[|\Z)", text)
    out = {}
    if body:
        for k in ("name", "version", "requires-python"):
            m = re.search(rf"(?m)^{k}\s*=\s*[\"']([^\"']+)", body.group(1))
            if m:
                out[k] = m.group(1)
        m = re.search(r"(?ms)^dependencies\s*=\s*\[(.*?)\]\s*$", body.group(1))
        if m:
            out["dependencies"] = [x or y for x, y in re.findall(r"\"([^\"]+)\"|'([^']+)'", m.group(1))]
    return out, {}


class Version:
    """One unpacked version: where to import it from and what it says about itself."""

    def __init__(self, root, spec, a, env):
        self.root, self.spec, self.eco = root, spec, a.eco
        self.version = self.needs_lang = None
        self.deps, self.commands, self.notes = {}, set(), []
        self.meta_read = True
        self.built, self.gaps, self.missing, self.types_only = True, [], [], False
        (self.npm if a.eco == "npm" else self.python)(a)
        self.label = self.version or spec

    def npm(self, a):
        try:
            d = json.loads(text_of(self.root / "package.json"))
            assert isinstance(d, dict)
        except (ValueError, AssertionError):
            fail(f"{self.spec}: no readable package.json at the top of the package")
        if d.get("name") != a.package:
            fail(f"{self.spec} holds {d.get('name')}, not {a.package}")
        self.data, self.version = d, d.get("version")
        self.needs_lang = (d.get("engines") or {}).get("node") if isinstance(d.get("engines"), dict) else None
        self.deps = {**{k: str(v) for k, v in (d.get("dependencies") or {}).items()},
                     **{f"{k} (peer)": str(v) for k, v in (d.get("peerDependencies") or {}).items()}}
        b = d.get("bin")
        self.commands = set(b) if isinstance(b, dict) else {a.package.split("/")[-1]} if b else set()
        kinds = {p.suffix for r, p in self.files()}
        self.types_only = not kinds & {".js", ".mjs", ".cjs", ".node", ".wasm"} and any(r.endswith((".d.ts", ".d.mts", ".d.cts")) for r, _ in self.files())
        main = d.get("main") or d.get("module")
        if isinstance(main, str) and main and not self.types_only and not any((self.root / (main + x)).exists() for x in ("", ".js", ".cjs", ".json", "/index.js")):
            self.gaps.append(f"its main file {main}")
        self.scripts = {k: v for k, v in (d.get("scripts") or {}).items() if k in ("preinstall", "install", "postinstall")}

    def python(self, a):
        r = self.root
        info = sorted(r.glob("*.dist-info")) or sorted(r.glob("*.egg-info"))
        src = r / "src"
        built = bool(info) and any((i / "RECORD").exists() for i in info)
        has = lambda d: d.is_dir() and any((x / "__init__.py").exists() for x in d.iterdir() if x.is_dir())
        self.path = src if not built and (has(src) or src.is_dir() and any(src.glob("*.py"))) else r
        names = set()
        for x in self.path.iterdir():
            if x.is_dir() and re.fullmatch(r"[A-Za-z_]\w*", x.name) and (built or x.name not in NOT_PACKAGE or norm(x.name) == norm(a.package)):
                if (x / "__init__.py").exists() or built and any(x.rglob("*.py")) or norm(x.name) == norm(a.package):
                    names.add(x.name)
            elif x.suffix in (".py", ".so", ".pyd") and (built or x.name not in ("setup.py", "conftest.py", "noxfile.py", "tasks.py")):
                names.add(x.name.split(".")[0])
        close = {n for n in names if norm(n) == norm(a.package)}
        self.names = set(a.import_name) or (close if close and not built else names)
        if not self.names:
            fail(f"{self.spec}: found no Python package or module to import; name it with --import-name")
        for n in list(self.names):
            d = self.path / n
            while d.is_dir() and not (d / "__init__.py").exists() and not a.import_name:  # google/cloud/storage style folders
                kids = [k for k in d.iterdir() if k.is_dir() and k.name != "__pycache__"]
                if len(kids) != 1 or any(d.glob("*.py")):
                    break
                self.names.discard(n)
                d, n = kids[0], f"{n}.{kids[0].name}"
                self.names.add(n)
        self.built = built
        if not built:
            self.gaps = self.missing_files()
        meta = next((text_of(i / f) for i in info for f in ("METADATA", "PKG-INFO") if (i / f).exists()), "") or text_of(r / "PKG-INFO")
        got = []
        if meta:
            head = re.split(r"\n\s*\n", meta.replace("\r\n", "\n"), maxsplit=1)[0]
            field = lambda k: [m.strip() for m in re.findall(rf"(?m)^{k}: (.*)$", head)]
            self.version, self.needs_lang = (field("Version") or [None])[0], (field("Requires-Python") or [None])[0]
            named, got = field("Name"), field("Requires-Dist")
            for i in info:
                c = configparser.ConfigParser(delimiters=("=",), strict=False, interpolation=None)
                c.optionxform = str
                try:
                    c.read_string(text_of(i / "entry_points.txt"))
                    self.commands |= set(c["console_scripts"]) if c.has_section("console_scripts") else set()
                except configparser.Error:
                    pass
        else:
            p, _ = toml_bits(text_of(r / "pyproject.toml"))
            named = [p["name"]] if p.get("name") else []
            self.version, self.needs_lang, got = p.get("version"), p.get("requires-python"), p.get("dependencies") or []
            self.commands = set(p.get("scripts") or {})
            dynamic = p.get("dynamic") or []
            if not p or "dependencies" in dynamic:
                c = configparser.ConfigParser(strict=False, interpolation=None)
                try:
                    c.read_string(text_of(r / "setup.cfg"))
                except configparser.Error:
                    pass
                self.needs_lang = self.needs_lang or c.get("options", "python_requires", fallback=None)
                req = c.get("options", "install_requires", fallback=None)
                got = [x for x in (req or "").splitlines() if x.strip()]
                if req is None:
                    self.meta_read = False
                    m = re.search(r"python_requires\s*=\s*[\"']([^\"']+)", text_of(r / "setup.py"))
                    self.needs_lang = self.needs_lang or (m and m.group(1))
        if named and norm(named[0]) != norm(a.package):
            fail(f"{self.spec} holds {named[0]}, not {a.package}")
        for line in got:
            q = requirement(line)
            if q:
                e = re.search(r"extra\s*==\s*[\"']([^\"']+)", q[3])
                if not e or norm(e.group(1)) in a.extras:
                    self.deps[q[0] + (" ; " + q[3].replace("'", '"') if q[3] and not e else "")] = q[2]

    def missing_files(self):
        """Files the build would create or collect that this source does not have."""
        out, conf = [], {n: text_of(self.root / n) for n in ("pyproject.toml", "setup.cfg", "setup.py")}
        joined = "\n".join(conf.values())
        for f in dict.fromkeys(re.findall(r"(?m)^\s*[\"']?(?:write_to|version[_-]file|build-file)[\"']?\s*=\s*[\"']?([\w./-]+)", joined)):
            if not (self.root / f).exists():
                out.append(f"generated file {f}")
        if re.search(r"\bext_modules\b|\bcffi_modules\b|tool\.maturin|setuptools[-_]rust|\bmypycify\b|\bcythonize\b", joined):
            out.append("compiled modules")
        po = [p for p in self.path.rglob("*.po")]
        raw = [p for p in po if not p.with_suffix(".mo").exists()]
        if raw:
            out.append(f"compiled translations ({len(raw)} .po file(s) with no .mo)")
        data = ((toml_bits(conf["pyproject.toml"])[1].get("tool") or {}).get("setuptools") or {}).get("package-data") or {}
        for pkg, globs in data.items() if isinstance(data, dict) else []:
            for g in globs if isinstance(globs, list) else []:
                base = self.path / ("" if pkg == "*" else pkg.replace(".", "/"))
                try:
                    if base.is_dir() and not any(base.rglob(g) if pkg == "*" else base.glob(g)):
                        out.append(f"data files {pkg}: {g}")
                except (ValueError, NotImplementedError):
                    pass
        return out

    def files(self):
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and not {"__pycache__", "node_modules"} & set(p.relative_to(self.root).parts) and not any(x.endswith((".dist-info", ".egg-info")) for x in p.parts):
                yield p.relative_to(self.root).as_posix(), p

    def languages(self):
        out = set()
        for rel, p in self.files():
            m = re.search(r"(?:^|/)locales?/([A-Za-z]{2,3}(?:[-_][A-Za-z]{2,4})?)(?:/|\.(?:js|json|mjs|cjs|py|ya?ml)$)", rel)
            if m:
                out.add(m.group(1))
        return out

    def changelog(self):
        for n in sorted(self.root.iterdir()):
            if n.is_file() and re.match(r"(?i)(changelog|changes|history|news|release[-_ ]?notes|releases)(\.|$)", n.name):
                return n
        return None


# ---------------------------------------------------------------- where the project uses it

class Uses:
    """Every place the project touches the package. A chain is [root, step, step...]; a step is a name or a call."""

    def __init__(self):
        self.names, self.chains, self.commands, self.config, self.pins, self.notes = {}, {}, [], [], [], []
        self.files = set()
        self.extends = set()

    def name(self, n, where, kind, shape=None):
        u = self.names.setdefault(n, {"at": [], "imports": [], "kinds": set(), "calls": []})
        spot = u["imports" if kind == "import" else "at"]
        if where not in spot:
            spot.append(where)
        u["kinds"].add(kind)
        if shape and not any(c["shape"] == shape for c in u["calls"]):
            u["calls"].append({"shape": shape, "at": where})
        self.files.add(where.rsplit(":", 1)[0])

    def chain(self, steps, where):
        k = json.dumps(steps)
        self.chains.setdefault(k, []).append(where)

    def record(self, steps, where):
        """Record a full chain and each call inside it."""
        shown = steps[0]
        for i, s in enumerate(steps[1:], 1):
            if isinstance(s, dict):
                self.name(shown, where, "call", {"n": len(s["args"]), "kw": sorted(s["kw"]), "star": s["star"]})
                shown += "()"
            else:
                shown += "." + s
        if not isinstance(steps[-1], dict):
            self.name(shown, where, "name")
        self.chain(steps, where)


class PyScan(ast.NodeVisitor):
    """Follows imports, simple aliases and variables that hold a call's result. Scopes are handled, types are not."""

    def __init__(self, uses, path, names):
        self.u, self.path, self.pkgs = uses, path, names
        self.env, self.later, self.own = [{}], [], []

    def mine(self, mod):
        return any(mod == p or mod.startswith(p + ".") for p in self.pkgs)

    def at(self, node):
        return f"{self.path}:{node.lineno}"

    def look(self, key):
        for e in reversed(self.env):
            if key in e:
                return e[key]
        return None

    def module(self, tree):
        self.visit(tree)
        while self.later:
            node, env = self.later.pop(0)
            self.env = env
            args = node.args
            for x in [*getattr(args, "posonlyargs", []), *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if x:
                    self.env[-1][x.arg] = None
            for s in node.body if isinstance(node.body, list) else [node.body]:
                self.visit(s)

    def func(self, node):
        for d in getattr(node, "decorator_list", []):
            self.visit(d)
        for d in [*node.args.defaults, *filter(None, node.args.kw_defaults)]:
            self.visit(d)
        if not isinstance(node, ast.Lambda):
            for x in ast.walk(node.args):
                if isinstance(x, ast.arg) and x.annotation:
                    self.visit(x.annotation)
            if node.returns:
                self.visit(node.returns)
            self.env[-1].pop(node.name, None)
        self.later.append((node, self.env + [{}]))

    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = func

    def visit_ClassDef(self, node):
        for b in node.bases:
            c = self.steps(b)
            if c and len(c) == 1:
                self.u.name(c[0], self.at(b), "subclass")
                self.u.extends.add(c[0])
        for x in [*node.decorator_list, *node.bases, *node.keywords]:
            self.visit(x)
        self.env.append({})
        for s in node.body:
            self.visit(s)
        self.env.pop()

    def bind(self, name, value):
        old = self.env[-1].get(name)
        if value is None and old and isinstance(old, list) and len(old) == 1:
            return  # try: import pkg / except ImportError: import other as pkg
        self.env[-1][name] = value

    def visit_Import(self, node):
        for x in node.names:
            if self.mine(x.name):
                self.u.name(x.name, self.at(node), "import")
                self.bind(x.asname or x.name.split(".")[0], [x.name if x.asname else x.name.split(".")[0]])
            elif not any(p.startswith(x.name.split(".")[0] + ".") for p in self.pkgs):
                self.bind(x.asname or x.name.split(".")[0], None)

    def visit_ImportFrom(self, node):
        mod = node.module or ""
        near = not node.level and any(p.startswith(mod + ".") for p in self.pkgs)
        for x in node.names:
            full = f"{mod}.{x.name}"
            if node.level or not (self.mine(mod) or near and self.mine(full)):
                self.bind(x.asname or x.name, None)
            elif x.name == "*":
                self.u.name(mod, self.at(node), "import")
                self.u.notes.append(f"{self.at(node)}: 'from {mod} import *' hides which names are used")
            else:
                self.u.name(full, self.at(node), "import")
                self.bind(x.asname or x.name, [full])

    def value(self, node):
        try:
            v = ast.literal_eval(node)
            if len(repr(v)) < 200:
                return repr(v)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            pass
        c = self.steps(node)
        return f"REF({c[0]!r})" if c and len(c) == 1 else "ANY"

    def steps(self, node):
        if isinstance(node, ast.Name):
            v = self.look(node.id)
            return list(v) if v else None
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in ("self", "cls"):
                v = next((e["self." + node.attr] for e in reversed(self.env) if e.get("self." + node.attr)), None)
                return list(v) if v else None
            c = self.steps(node.value)
            if not c:
                return None
            if len(c) == 1:
                full = f"{c[0]}.{node.attr}"
                return [full] if self.mine(full) or any(p.startswith(full + ".") for p in self.pkgs) else None
            return c + [node.attr]
        if isinstance(node, ast.Call):
            c = self.steps(node.func)
            if not c or len(c) > 8:
                return None
            star = any(isinstance(x, ast.Starred) for x in node.args) or any(k.arg is None for k in node.keywords)
            return c + [{"args": [self.value(x) for x in node.args if not isinstance(x, ast.Starred)],
                         "kw": {k.arg: self.value(k.value) for k in node.keywords if k.arg}, "star": star}]
        if isinstance(node, ast.Await):
            return None
        return None

    def visit_Call(self, node):
        f = node.func
        dyn = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if dyn in ("import_module", "__import__") and node.args and isinstance(node.args[0], ast.Constant) and self.mine(str(node.args[0].value)):
            self.u.name(str(node.args[0].value), self.at(node), "import")
            self.u.notes.append(f"{self.at(node)}: imported by name at run time; its uses are not followed")
        if dyn == "getattr" and node.args and self.steps(node.args[0]):
            self.u.notes.append(f"{self.at(node)}: getattr on the package; the name is chosen at run time")
        if not self.take(node):
            self.visit(f)
        for x in node.args:
            self.visit(x)
        for k in node.keywords:
            self.visit(k.value)

    def take(self, node):
        c = self.steps(node)
        if not c:
            return False
        self.u.record(c, self.at(node))
        while isinstance(node, (ast.Call, ast.Attribute)):  # arguments of inner calls may use the package too
            node = node.func if isinstance(node, ast.Call) else node.value
            if isinstance(node, ast.Call):
                for x in [*node.args, *[k.value for k in node.keywords]]:
                    self.visit(x)
        return True

    def visit_Attribute(self, node):
        if not self.take(node):
            self.visit(node.value)

    def visit_Name(self, node):
        v = self.look(node.id)
        if v and len(v) == 1 and isinstance(node.ctx, ast.Load) and v[0] not in self.pkgs:
            self.u.record(list(v), self.at(node))

    def assign(self, target, value):
        c = self.steps(value) if value is not None else None
        if isinstance(target, ast.Name):
            if c is None and isinstance(value, ast.Constant) and value.value is None:
                self.bind(target.id, None)
            else:
                self.env[-1][target.id] = c
        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self" and len(self.env) > 1:
            self.env[-2]["self." + target.attr] = c
        elif isinstance(target, (ast.Tuple, ast.List)):
            for t in target.elts:
                self.assign(t, None)

    def visit_Assign(self, node):
        self.visit(node.value)
        for t in node.targets:
            self.assign(t, node.value)

    def visit_AnnAssign(self, node):
        self.visit(node.annotation)
        if node.value:
            self.visit(node.value)
            self.assign(node.target, node.value)

    def visit_For(self, node):
        self.visit(node.iter)
        self.assign(node.target, None)
        for s in [*node.body, *node.orelse]:
            self.visit(s)

    visit_AsyncFor = visit_For

    def visit_withitem(self, node):
        self.visit(node.context_expr)
        if node.optional_vars:
            self.assign(node.optional_vars, None)


STRINGS = r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'"
WORD = r"[A-Za-z_$][\w$]*"


def close_at(text, i):
    """Index of the bracket that closes the one at i, or None. Strings must already be blanked."""
    depth = 0
    for j in range(i, min(len(text), i + 5000)):
        if text[j] in "([{":
            depth += 1
        elif text[j] in ")]}":
            depth -= 1
            if not depth:
                return j
    return None


def js_value(src):
    s = src.strip()
    rest = re.sub(STRINGS + r"|`[^`$\\]*`", "0", s)
    rest = re.sub(rf"([{{,]\s*){WORD}\s*:", r"\1", rest)
    if s and len(s) < 200 and re.fullmatch(r"(?:-?\d[\d._]*(?:e[+-]?\d+)?n?|true|false|null|undefined|[\s,:\[\]{}])+", rest, re.I):
        return s
    return "ANY"


def js_scan(uses, rel, text, pkg):
    blank = lambda m: re.sub(r"[^\n]", " ", m.group())
    code = re.sub(STRINGS + r"|`(?:[^`\\]|\\.)*`|/\*.*?\*/|(?<!:)//[^\n]*", lambda m: m.group() if m.group()[0] in "\"'`" else blank(m), text, flags=re.S)
    bare = re.sub(STRINGS, lambda m: m.group()[0] + " " * (len(m.group()) - 2) + m.group()[0], code)
    where = lambda i: f"{rel}:{code.count(chr(10), 0, i) + 1}"
    spec = r"[\"'](" + re.escape(pkg) + r"(?:/[^\"']*)?)[\"']"
    if pkg not in code:
        return
    bound, spans = {}, []
    root = lambda s, mode, path: f"{s}|{mode}|{path}"

    def bind(local, s, mode, path, i):
        bound[local] = [root(s, mode, path)]
        uses.name(root(s, mode, path), where(i), "import")

    def braces(body, s, mode, i, sep):
        for part in body.split(","):
            m = re.match(rf"\s*(type\s+)?({WORD})(?:\s*{sep}\s*({WORD}))?", part)
            if m and m.group(1):
                uses.name(root(s, mode, m.group(2)), where(i), "type")
            elif m:
                bind(m.group(3) or m.group(2), s, mode, m.group(2), i)
    for m in re.finditer(rf"\bimport\s+(type\s+)?(?:({WORD})\s*,?\s*)?(?:\{{([^}}]*)\}}|\*\s*as\s+({WORD}))?\s*from\s*{spec}", code):
        spans.append(m.span())
        if m.group(1):
            for n in [m.group(2) and "default", *(x.split()[0] for x in (m.group(3) or "").split(",") if x.strip())]:
                if n:
                    uses.name(root(m.group(5), "import", n), where(m.start()), "type")
            continue
        if m.group(2):
            bind(m.group(2), m.group(5), "import", "default", m.start())
        if m.group(3):
            braces(m.group(3), m.group(5), "import", m.start(), "as")
        if m.group(4):
            bind(m.group(4), m.group(5), "import", "", m.start())
    for m in re.finditer(rf"\bexport\s*(?:\{{([^}}]*)\}}|\*(?:\s*as\s+{WORD})?)\s*from\s*{spec}", code):
        spans.append(m.span())
        for part in (m.group(1) or "").split(","):
            if part.strip() and not part.strip().startswith("type "):
                uses.name(root(m.group(2), "import", part.split()[0]), where(m.start()), "name")
        if not m.group(1):
            uses.name(root(m.group(2), "import", ""), where(m.start()), "import")
            uses.notes.append(f"{where(m.start())}: re-exports the whole package; its users are not followed")
    for m in re.finditer(rf"\bimport\s*{spec}", code):
        uses.name(root(m.group(1), "import", ""), where(m.start()), "import")
    for m in re.finditer(rf"\b(require|import)\s*\(\s*{spec}\s*\)", code):
        mode, s = m.group(1), m.group(2)
        before = re.search(rf"\b(?:const|let|var)\s+(?:({WORD})|\{{([^}}]*)\}})\s*=\s*(?:await\s+)?$", code[max(0, m.start() - 400):m.start()])
        prop = re.match(rf"\.({WORD})", code[m.end():])
        uses.name(root(s, mode, ""), where(m.start()), "import")
        if before and before.group(1):
            bind(before.group(1), s, mode, prop.group(1) if prop else "", m.start())
        elif before:
            braces(before.group(2), s, mode, m.start(), ":")
        elif mode == "require":
            follow(uses, code, bare, m.end(), [root(s, mode, "")], where(m.start()))
        spans.append((m.start() - (len(before.group()) if before else 0), m.end()))
    if re.search(rf"\b(?:jest|vi)\.mock\(\s*{spec}", code):
        uses.notes.append(f"{rel}: tests replace the package with a mock, so they can't show a change in it")
    for _ in range(2):  # variables that hold the result of a call
        for m in re.finditer(rf"\b(?:const|let|var)\s+({WORD})\s*=\s*(new\s+)?({WORD})", bare):
            if m.group(3) in bound and m.group(1) not in bound:
                got = follow(None, code, bare, m.end(), list(bound[m.group(3)]), "", bool(m.group(2)))
                if len(got) > 1 and isinstance(got[-1], dict):
                    bound[m.group(1)] = got
    if not bound:
        return
    for m in re.finditer(r"(?<![\w$.])(" + "|".join(re.escape(b) for b in sorted(bound, key=len, reverse=True)) + r")(?![\w$])", bare):
        if any(x <= m.start() < y for x, y in spans):
            continue
        tail = bare[m.end():m.end() + 20]
        if re.match(r"\s*:(?!:)", tail) and re.search(r"[{,]\s*$", bare[max(0, m.start() - 40):m.start()]):
            continue
        if re.search(r"\b(?:const|let|var|function|class)\s+$", bare[max(0, m.start() - 12):m.start()]):
            continue
        if re.search(r"\bextends\s+$", bare[max(0, m.start() - 12):m.start()]) and len(bound[m.group(1)]) == 1:
            uses.extends.add(bound[m.group(1)][0])
        base = bound[m.group(1)]
        if len(base) > 1 and not re.match(r"\s*\??\.", tail):
            continue
        new = bool(re.search(r"\bnew\s+$", bare[max(0, m.start() - 8):m.start()]))
        follow(uses, code, bare, m.end(), list(base), where(m.start()), new)


def follow(uses, code, bare, i, steps, where, new=False):
    """Read .name and (args) after position i and record the chain."""
    while len(steps) < 9:
        m = re.match(rf"\s*\??\.\s*({WORD})", bare[i:i + 200])
        if m:
            if len(steps) == 1:
                s, mode, path = steps[0].split("|")
                steps = [f"{s}|{mode}|{path + '.' if path else ''}{m.group(1)}"]
            else:
                steps.append(m.group(1))
            i += m.end()
            continue
        m = re.match(r"\s*(?:\?\.)?(?:<[\w\s,\[\]|.]*>)?\(", bare[i:i + 200])
        end = close_at(bare, i + m.end() - 1) if m else None
        if end is None:
            break
        parts, last = [], i + m.end()
        j = last
        while j < end:
            if bare[j] in "([{":
                j = close_at(bare, j) or end
            elif bare[j] == ",":
                parts.append(code[last:j])
                last = j + 1
            j += 1
        if code[last:end].strip():
            parts.append(code[last:end])
        steps.append({"args": [js_value(p) for p in parts if not p.strip().startswith("...")], "kw": {}, "star": any(p.strip().startswith("...") for p in parts), "new": new})
        new = False
        i = end + 1
    if uses:
        uses.record(steps, where)
    return steps


REQ_FILE = re.compile(r"(?i)^((.*requirements.*|constraints.*)\.(txt|in)|pyproject\.toml|setup\.(py|cfg)|Pipfile|environment\.ya?ml|package\.json)$")
RUNS = re.compile(r"(?i)(^(makefile|dockerfile|procfile|justfile|package\.json|tox\.ini|noxfile\.py)|\.(sh|bash|ya?ml|toml|cfg|mk))$")


def scan(a, names, commands):
    u = Uses()
    cmd = re.compile(r"(?:^|[\s\"'`;&|(=:/])((?:" + "|".join(re.escape(c) for c in sorted(commands, key=len, reverse=True)) + r")(?=[\s\"'`;&|)]|$)[^\n;&|]*)") if commands else None
    mod = re.compile(r"-m[\s\"',]+(" + "|".join(re.escape(n) for n in names) + r")\b[^\n;&|]*") if names else None
    title = [re.escape(x) for x in {a.package, *names}]
    config = re.compile(r"(?:^\s*\[(?:tool[.:])?(?:" + "|".join(title) + r")(?:[.:\]])|[\"'](?:" + "|".join(title) + r")\.[\w.]+[\"'])")
    own = re.compile(r"^\.?(" + "|".join(title) + r")(rc)?(\.(ini|cfg|toml|json|ya?ml|js|cjs|mjs|ts)|rc|\.config\.\w+)?$")
    code_files = 0
    for f in walk(a.project):
        rel = f.relative_to(a.project).as_posix()
        if f.stat().st_size > 3_000_000:
            continue
        py = f.suffix in (".py", ".pyw", ".ipynb") and a.eco == "python"
        js = f.suffix in JS and a.eco == "npm" and not f.name.endswith((".d.ts", ".min.js"))
        plain = REQ_FILE.match(f.name) or RUNS.search(f.name)
        if own.match(f.name) and not py and f.suffix != ".md":
            u.config.append((f"{rel}:1", "config file"))
        if not (py or js or plain):
            continue
        text = text_of(f)
        if py or js:
            code_files += 1
        if py:
            blocks = [(rel, text)]
            if f.suffix == ".ipynb":
                try:
                    cells = [c for c in json.loads(text).get("cells", []) if c.get("cell_type") == "code"]
                    blocks = [(f"{rel}#cell{n}", re.sub(r"(?m)^(\s*)[%!].*$", r"\1pass", "".join(c.get("source", "")))) for n, c in enumerate(cells, 1)]
                except (ValueError, AttributeError):
                    blocks = []
            env = [{}]
            for where, src in blocks:
                try:
                    tree = ast.parse(src)
                except (SyntaxError, ValueError, RecursionError) as e:
                    if any(n.split(".")[0] in src for n in names):
                        u.notes.append(f"{where}: not read, {type(e).__name__}: {e}")
                    continue
                s = PyScan(u, where, names)
                s.env = env[:1]
                s.module(tree)
        elif js:
            js_scan(u, rel, text, a.package)
        if f.name in ("package-lock.json",):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if len(line) > 2000:
                continue
            at = f"{rel}:{n}"
            if plain and not js and REQ_FILE.match(f.name):
                q = re.search(r"(?i)(?:^|[\"'\s])(" + re.sub(r"[-_.]", "[-_.]+", re.escape(a.package).replace("\\", "")) + r")(?![\w-])\s*(?:\[([^\]]*)\])?\"?\s*[:=]?\s*\"?([^\"';#]*)", line)
                if q and not line.lstrip().startswith(("#", "name", "[")) and re.search(r"\d|\*|latest|^\s*[-\w.\[\]]+\s*$", q.group(3) + q.group(0)):
                    u.pins.append((at, line.strip().strip(",")))
                    a.extras |= {norm(x.strip()) for x in (q.group(2) or "").split(",") if x.strip()}
                    continue
            m = (cmd.search(line) if cmd and plain and not REQ_FILE.match(f.name) or cmd and f.name == "package.json" else None) or (mod.search(line) if mod else None)
            if m and not line.lstrip().startswith("#"):
                u.commands.append((at, m.group(1) if m.re is cmd else m.group(0)))
            elif config.search(line) and not (js or line.lstrip().startswith(("import ", "from ", "#"))):
                u.config.append((at, line.strip()[:100]))
    for x in u.names.values():
        x["at"] = x["at"] or x["imports"]
    u.code_files = code_files
    return u


# ---------------------------------------------------------------- run-time comparison of the names used

PROBE_PY = r"""
import importlib, importlib.metadata, inspect, json, re, sys, warnings
NoDist = importlib.metadata.PackageNotFoundError
job = json.load(open(sys.argv[1])); res = {}
seen = []
warnings.simplefilter("always")
warnings.showwarning = lambda m, c, *a, **k: seen.append((c.__name__, str(m)))
def resolve(path):
    parts = path.split("."); obj, err = None, None
    for i in range(len(parts), 0, -1):
        try: obj = importlib.import_module(".".join(parts[:i])); break
        except ModuleNotFoundError as e:
            if isinstance(e, NoDist) or not (e.name and (".".join(parts[:i]) + ".").startswith(e.name + ".")): raise
            err = e
    else: raise err
    for p in parts[i:]: obj = getattr(obj, p)
    return obj
def params(sig):
    return [[p.name, int(p.kind), None if p.default is p.empty else re.sub(r" at 0x\w+", "", repr(p.default))] for p in sig.parameters.values()]
for name, calls in job["names"].items():
    r = res[name] = {"ok": True, "calls": []}
    del seen[:]
    base, _, rest = name.partition("()")
    try:
        obj, extra = resolve(base), 0
        if rest:
            if not inspect.isclass(obj) or "()" in rest or rest.count(".") != 1:
                r["ok"] = None; continue
            cls, m = obj, rest[1:]
            raw = inspect.getattr_static(cls, m, None)
            if raw is None:
                src = ""
                for k in cls.__mro__[:-1]:
                    try: src += inspect.getsource(k)
                    except Exception: src = None; break
                gone = src is not None and not re.search(r"\b%s\b" % re.escape(m), src) and not hasattr(cls, "__getattr__")
                r.update(ok=False if gone else None, error="%s has no '%s'" % (base, m)); continue
            obj = getattr(cls, m)
            extra = 0 if isinstance(raw, (classmethod, staticmethod)) else 1
        r["kind"] = "class" if inspect.isclass(obj) else "module" if inspect.ismodule(obj) else "callable" if callable(obj) else type(obj).__name__
        r["callable"] = callable(obj)
        r["warn"] = [list(x) for x in seen if re.search("Deprecat|FutureWarn", x[0])]
        try: r["file"], r["line"] = inspect.getsourcefile(inspect.unwrap(obj)), inspect.getsourcelines(inspect.unwrap(obj))[1]
        except Exception: pass
        if inspect.isroutine(obj):
            try: r["says"] = bool(re.search(r"(Pending)?DeprecationWarning|FutureWarning|@deprecated|deprecated::", inspect.getsource(obj)))
            except Exception: pass
        if r["callable"]:
            try: sig = inspect.signature(obj)
            except (ValueError, TypeError): sig = None
            if sig:
                r["params"] = params(sig)[extra:]
                for c in calls:
                    try: sig.bind(*[0] * (c["n"] + extra), **{k: 0 for k in c["kw"]}); r["calls"].append(None)
                    except TypeError as e: r["calls"].append(str(e))
    except BaseException as e:
        if isinstance(e, KeyboardInterrupt): raise
        own = isinstance(e, AttributeError) or isinstance(e, ModuleNotFoundError) and any(e.name and (e.name == p or e.name.startswith(p + ".")) for p in job["pkgs"])
        r.update(ok=False if own else "error", error="%s: %s" % (type(e).__name__, e), etype=type(e).__name__)
        if isinstance(e, ImportError): r["outside"] = not own
        plain = lambda n: re.sub(r"[-_.]+", "-", str(n)).lower()
        if isinstance(e, NoDist):
            if plain(e.name) == plain(job["pkg"]): r["unbuilt"] = "the package's installed metadata"
            else: r.update(ok="error", outside=True)
        elif own and isinstance(e, ModuleNotFoundError) and not (base + ".").startswith(e.name + "."): r["unbuilt"] = "module " + e.name
where = {}
for p in job["pkgs"]:
    try: m = importlib.import_module(p); where[p] = getattr(m, "__file__", None) or list(getattr(m, "__path__", [""]))[0]
    except BaseException as e: where[p] = None; res.setdefault("", {"error": "%s: %s" % (type(e).__name__, e), "etype": type(e).__name__, "lost": getattr(e, "name", None)})
json.dump({"names": res, "where": where}, open(sys.argv[2], "w"))
"""

PROBE_JS = r"""
import { readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
const job = JSON.parse(readFileSync(process.argv[2], 'utf8')), names = {}, mods = {};
const require = createRequire(import.meta.url);
async function load(spec, mode) {
  const k = spec + '|' + mode;
  if (!(k in mods)) { try { mods[k] = { v: mode === 'require' ? require(spec) : await import(spec) }; } catch (e) { mods[k] = { e }; } }
  return mods[k];
}
for (const name of Object.keys(job.names)) {
  const [base, rest] = [name.split('()')[0], name.slice(name.split('()')[0].length)];
  const [spec, mode, path] = base.split('|'), r = names[name] = { ok: true, calls: [] };
  if (rest) { r.ok = null; continue; }
  const m = await load(spec, mode);
  if (m.e) {
    const t = String(m.e.message).split('\n')[0], c = m.e.code || m.e.name;
    const missing = /Cannot find (?:package|module) '([^']+)'/.exec(t);
    const gone = c === 'ERR_PACKAGE_PATH_NOT_EXPORTED' || c === 'ERR_REQUIRE_ESM' || (missing && spec !== job.pkg && (missing[1] === spec || missing[1].endsWith('/node_modules/' + spec)));
    Object.assign(r, { ok: gone ? false : 'error', error: c + ': ' + t, etype: c, outside: !!missing });
    continue;
  }
  let at = [m.v, m.v && m.v.default].map(root => path ? path.split('.').reduce((o, p) => (o == null ? undefined : o[p]), root) : root);
  const v = at[0] === undefined && path ? at[1] : at[0];
  if (v === undefined) { r.ok = false; r.error = 'not exported'; continue; }
  r.kind = r.callable = typeof v === 'function'; r.kind = typeof v;
}
writeFileSync(process.argv[3], JSON.stringify({ names, where: {} }));
"""

GUARD_JS = r"""
const fs = require('fs'), net = require('net'), log = process.env.NOBLUFF_LOG, warn = process.env.NOBLUFF_WARN;
if (process.env.NOBLUFF_OFFLINE) {
  const real = net.Socket.prototype.connect;
  net.Socket.prototype.connect = function (...a) {
    const o = Array.isArray(a[0]) ? a[0][0] : a[0], h = o && o.host;
    if (o && o.path || !h || ['localhost', '127.0.0.1', '::1'].includes(h)) return real.apply(this, a);
    throw new Error('network is blocked while cases run');
  };
}
if (warn) {
  const put = m => fs.appendFileSync(warn, JSON.stringify(['DeprecationWarning', String(m).split('\n')[0]]) + '\n');
  process.on('warning', w => { if (/Deprecat/.test(w.name)) put(w.message); });
  for (const k of ['warn', 'error']) { const real = console[k]; console[k] = (...a) => { if (/deprecat/i.test(String(a[0]))) put(a[0]); else real.apply(console, a); }; }
}
const part = '/node_modules/' + process.env.NOBLUFF_PKG + '/', hooks = require('module').registerHooks;
if (log && hooks) {
  let done = false;
  hooks({ load(url, context, next) { if (!done && url.includes(part)) { done = true; fs.appendFileSync(log, require('url').fileURLToPath(url) + '\n'); } return next(url, context); } });
} else if (log) process.on('exit', () => {
  for (const f of Object.keys(require.cache)) if (f.replace(/\\/g, '/').includes(part)) { fs.appendFileSync(log, f + '\n'); break; }
});
"""

SITE_PY = r"""
import atexit, os, sys
def _nobluff(log=os.environ.get("NOBLUFF_LOG"), names=os.environ.get("NOBLUFF_PKG", "").split(",")):
    for n in names:
        m = sys.modules.get(n)
        f = m and (getattr(m, "__file__", None) or next(iter(getattr(m, "__path__", [])), None))
        if f and log:
            with open(log, "a") as h: h.write(str(f) + "\n")
atexit.register(_nobluff)
_here = os.path.dirname(os.path.abspath(__file__))
_path = list(sys.path)
sys.path[:] = [p for p in sys.path if os.path.abspath(p) != _here]
sys.modules.pop("sitecustomize", None)
try: import sitecustomize
except ImportError: pass
sys.path[:] = _path
"""

RUN_PY = r"""
import json, os, re, runpy, socket, sys, warnings
log = os.environ["NOBLUFF_WARN"]; seen = set()
warnings.simplefilter("always")
def show(m, c, *a, **k):
    key = (c.__name__, str(m))
    if re.search("Deprecat|FutureWarn", key[0]) and key not in seen:
        seen.add(key)
        with open(log, "a") as h: h.write(json.dumps(key) + "\n")
warnings.showwarning = show
real = socket.socket.connect
def connect(self, addr):
    if self.family == getattr(socket, "AF_UNIX", -1) or isinstance(addr, tuple) and addr[0] in ("localhost", "127.0.0.1", "::1"): return real(self, addr)
    raise OSError("network is blocked while cases run")
socket.socket.connect = connect
try:
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (4 << 30, resource.getrlimit(resource.RLIMIT_AS)[1]))
except Exception: pass
sys.path[0] = os.getcwd()
sys.path.append(sys.path.pop(0))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""

STARTER_PY = r'''"""Cases for @@PKG@@, made from the calls this project makes. Edit freely.

Runs unchanged on both versions. Prints one JSON object per case. ANY tries many inputs, LANG tries
languages, REF names something in the package. Best edit: put your real values in place of ANY.
exact("where", "app.views.invoice", args(None)) runs only the values given, once. Use it for your own functions.
"""
import contextlib, copy, datetime, decimal, importlib, inspect, io, itertools, json, random, re, signal, types

ANY, LANG = object(), object()
PACKAGE = @@NAMES@@
LANGS = @@LANGS@@
INPUTS = [None, "", " ", "abc", "0", "5", "-1", "19.99", "1234.5", "1234.50", "1,234.5", "1.234,56", "1.234.567", "1 234", "1234567", "1e3", "nan", "2024-02-29",
          True, False, 0, 1, -1, 2, 0.5, -0.5, 1.005, 999, 999.99, 1000, 1001, 999999, 1000000, 1234567.891, 10**12, 10**21, 1e-7,
          float("nan"), float("inf"), b"abc", [], [1, 2, 3], ["a", "b"], {}, {"a": 1}, decimal.Decimal("1234.50"),
          datetime.date(2024, 2, 29), datetime.datetime(2024, 2, 29, 23, 59, 59), datetime.timedelta(days=1, seconds=1), datetime.timedelta(seconds=-1)]
todo, setters, names = [], [], set()


class REF(str): pass


def args(*a, **kw): return a, kw


def get(path):
    parts = path.split(".")
    for i in range(len(parts), 0, -1):
        try: obj = importlib.import_module(".".join(parts[:i]))
        except ModuleNotFoundError:
            if i == 1: raise
            continue
        for p in parts[i:]: obj = getattr(obj, p)
        return obj


def near(v):
    if isinstance(v, bool) or v is None or isinstance(v, REF): return []
    if isinstance(v, (int, float)): return INPUTS + [v - 1, v + 1, -v, str(v)]
    if isinstance(v, str): return INPUTS if re.fullmatch(r"\s*-?[\d.,]+\s*", v) else [None, "", " ", v.upper(), v + " "]
    return [None]


def weigh(v):
    """How likely a user is to send it: 0 most likely, 4 hardly ever."""
    if v is None: return 0
    if v == "" and isinstance(v, str): return 1
    if isinstance(v, bool): return 3
    if isinstance(v, (int, float)): return 2 if v == 0 or 1e-6 < abs(v) < 1e15 else 4
    if isinstance(v, str): return 4 if v == "nan" else 3 if v in (" ", "1e3") else 2
    return 4 if isinstance(v, (bytes, dict)) else 3


def fill(slots, vary=True):
    """(likelihood, values added, whole row) for each input to try. Likelihood -1 means exactly as written."""
    holes = [i for i, v in enumerate(slots) if v is ANY]
    langs = [i for i, v in enumerate(slots) if v is LANG]
    for lang in LANGS if langs else [None]:
        base = [lang if i in langs else v for i, v in enumerate(slots)]
        if not holes:
            yield (2 if langs else -1), base, base
            for i, v in enumerate(slots):
                for x in near(v) if vary and i not in langs else []:
                    yield weigh(x), [x], base[:i] + [x] + base[i + 1:]
            continue
        if len(holes) < 3: picks = itertools.product(INPUTS, repeat=len(holes))
        else:
            rng = random.Random(1)
            picks = ([rng.choice(INPUTS) for _ in holes] for _ in range(1500))
        for pick in picks:
            row = list(base)
            for i, x in zip(holes, pick): row[i] = x
            yield max(map(weigh, pick)), list(pick), row


def show(v, depth=0):
    if v is None or isinstance(v, (bool, int, float, str)) and type(v) in (bool, int, float, str): return v
    if depth > 4: return "..."
    if isinstance(v, (list, tuple)):
        out = [show(x, depth + 1) for x in v[:200]]
        return out if type(v) is list else {type(v).__name__: out}
    if isinstance(v, dict): return {(k if isinstance(k, str) else repr(k)): show(x, depth + 1) for k, x in list(v.items())[:200]}
    if isinstance(v, (set, frozenset)): return {"set": sorted(map(repr, v))}
    if isinstance(v, types.ModuleType): return "module " + v.__name__
    if isinstance(v, type): return "class " + v.__name__
    if callable(v) and hasattr(v, "__name__"): return "function " + v.__name__
    if inspect.isgenerator(v) or hasattr(v, "__next__"): return {"iterator": [show(x, depth + 1) for x in itertools.islice(v, 50)]}
    if type(v).__repr__ is object.__repr__:
        return {type(v).__name__: {k: show(x, depth + 1) for k, x in sorted(getattr(v, "__dict__", {}).items()) if not k.startswith("_")}}
    return re.sub(r" at 0x\w+", "", repr(v))


def expired(*_): raise TimeoutError("took over 2 seconds")


def run(at, root, steps, likely, added, slots, lang=None):
    values = copy.deepcopy(slots)
    k, title = 0, root
    plan = []
    for s in steps:
        if isinstance(s, str): plan.append(s); title += "." + s; continue
        a, kw = s
        a = values[k:k + len(a)]; k += len(a)
        kw = dict(zip(kw, values[k:k + len(kw)])); k += len(kw)
        plan.append((a, kw))
        title += "(" + ", ".join([*map(repr, a), *("%s=%r" % x for x in kw.items())]) + ")"
    title += " [%s]" % lang if lang else ""
    if title in names: return
    names.add(title)
    before, said = repr(values), io.StringIO()
    signal.setitimer(signal.ITIMER_REAL, 2)
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(io.StringIO()):
            obj = get(root)
            for s in plan:
                if isinstance(s, str): obj = getattr(obj, s)
                else: obj = obj(*[get(x) if isinstance(x, REF) else x for x in s[0]], **{n: get(x) if isinstance(x, REF) else x for n, x in s[1].items()})
            out = show(obj)
        if said.getvalue(): out = {"returned": out, "printed": said.getvalue()[:2000]}
        if repr(values) != before: out = {"returned": out, "inputs after": repr(values)[:2000]}
    except KeyboardInterrupt: raise
    except BaseException as e: out = {"raised": type(e).__name__, "message": re.sub(r" at 0x\w+", "", str(e))[:300]}
    finally: signal.setitimer(signal.ITIMER_REAL, 0)
    fn = root + "".join("." + s if isinstance(s, str) else "()" for s in steps[:-1]) + ("." + steps[-1] if steps and isinstance(steps[-1], str) else "")
    plain = [v for v in added if isinstance(v, str) or type(v) in (int, float) and v == v and abs(v) < 1e300]
    print(json.dumps({"case": title, "out": out, "fn": fn, "lang": lang, "at": at, "likely": likely, "in": plain}), flush=True)


def check(at, root, *steps): todo.append((at, root, steps, root.split(".")[0] in PACKAGE))


def exact(at, root, *steps):
    if any(v is ANY or v is LANG for s in steps if not isinstance(s, str) for v in [*s[0], *s[1].values()]):
        raise SystemExit("exact() needs real values, not ANY or LANG: %s at %s" % (root, at))
    todo.append((at, root, steps, None))


def language(root, call): setters.append((root, call))


def go():
    signal.signal(signal.SIGALRM, expired)
    flat = lambda steps: [v for s in steps if not isinstance(s, str) for v in [*s[0], *s[1].values()]]
    for at, root, steps, ours in todo:  # only the package's own calls get nearby values and every language
        for one in fill(flat(steps), ours): run(at, root, steps, *one)
    for root, (a, kw) in setters[:1]:
        for lang in LANGS:
            try: get(root)(*[lang if v is LANG else v for v in a], **{k: lang if v is LANG else v for k, v in kw.items()})
            except Exception as e:
                print(json.dumps({"case": "%s(%r)" % (root, lang), "out": {"raised": type(e).__name__, "message": str(e)[:300]}, "fn": root}), flush=True)
                continue
            for at, target, steps, ours in todo:
                for likely, added, row in itertools.islice(fill(flat(steps)), 150) if ours else []: run(at, target, steps, max(likely, 2) if likely < 0 else likely, added, row, lang)


# One line per different call in the project. The first value says where it is.
@@CALLS@@

go()
'''

STARTER_JS = r'''// Cases for @@PKG@@, made from the calls this project makes. Edit freely.
// Runs unchanged on both versions. Prints one JSON object per case. ANY tries many inputs.
// Best edit: put your real values in place of ANY.
// exact('where', './src/a.js|import|row', args(null)) runs only the values given, once. Use it for your own functions.
import { writeSync } from 'node:fs';
import { createRequire } from 'node:module';
import { inspect, types } from 'node:util';
import vm from 'node:vm';
const require = createRequire(import.meta.url), ANY = Symbol('ANY'), LANG = Symbol('LANG');
const LANGS = @@LANGS@@;
const INPUTS = () => [undefined, null, '', ' ', 'abc', '0', '5', '-1', '19.99', '1234.5', '1234.50', '1,234.5', '1.234,56', '1.234.567', '1 234', '1234567', '1e3', 'NaN', '2024-02-29',
  true, false, 0, 1, -1, 2, 0.5, -0.5, 1.005, 999, 999.99, 1000, 1001, 999999, 1000000, 1234567.891, 1e12, 1e21, 1e-7, NaN, Infinity,
  [], [1, 2, 3], ['a', 'b'], {}, { a: 1 }, new Date(Date.UTC(2024, 1, 29, 23, 59, 59)), x => x];
const mods = {}, names = new Set(), todo = [], setters = [], slow = {};
const exit = process.exit, step = new vm.Script('globalThis.__nobluff()');
const limited = f => { globalThis.__nobluff = f; return step.runInThisContext({ timeout: 1000 }); };  // stops endless loops
const args = (...a) => a, made = (...a) => Object.assign(a, { make: true });
const text = v => inspect(v, { depth: 4, breakLength: Infinity });

async function get(root) {
  const [spec, mode, path] = root.split('|'), k = spec + '|' + mode;
  mods[k] ??= mode === 'require' ? { v: require(spec) } : { v: await import(spec) };
  const m = mods[k].v, walk = o => (path ? path.split('.').reduce((x, p) => [x[0]?.[p], x[0]], [o, undefined]) : [o, undefined]);
  const a = walk(m);
  return a[0] === undefined && path && m.default ? walk(m.default) : a;
}

function near(v) {
  if (typeof v === 'number') return [...INPUTS(), v - 1, v + 1, -v, String(v)];
  if (typeof v === 'string') return /^\s*-?[\d.,]+\s*$/.test(v) ? INPUTS() : [undefined, null, '', ' ', v.toUpperCase(), v + ' '];
  return typeof v === 'boolean' || v == null ? [] : [null];
}

// How likely a user is to send it: 0 most likely, 4 hardly ever.
function weigh(v) {
  if (v === null) return 0;
  if (v === undefined || v === '') return 1;
  if (typeof v === 'number') return v === 0 || (Math.abs(v) > 1e-6 && Math.abs(v) < 1e15) ? 2 : 4;
  if (typeof v === 'string') return v === 'NaN' ? 4 : v === ' ' || v === '1e3' ? 3 : 2;
  return typeof v === 'function' || (typeof v === 'object' && !Array.isArray(v) && !types.isDate(v)) ? 4 : 3;
}

// [likelihood, values added, whole row]. Likelihood -1 means exactly as written.
function* fill(slots, vary = true) {
  const holes = slots.flatMap((v, i) => (v === ANY ? [i] : [])), langs = slots.includes(LANG);
  const one = (row, added) => [Math.max(...added.map(weigh)), added, row];
  for (const lang of langs ? LANGS : [null]) {
    const base = slots.map(v => (v === LANG ? lang : v)), put = (i, x, row = [...base]) => ((row[i] = x), row);
    if (!holes.length) { yield [langs ? 2 : -1, base, base]; if (vary) for (const [i, v] of slots.entries()) if (v !== LANG) for (const x of near(v)) yield one(put(i, x), [x]); }
    else if (holes.length === 1) for (const x of INPUTS()) yield one(put(holes[0], x), [x]);
    else if (holes.length === 2) for (const x of INPUTS()) for (const y of INPUTS()) yield one(put(holes[1], y, put(holes[0], x)), [x, y]);
    else { let seed = 1; const pick = () => INPUTS()[(seed = (seed * 48271) % 2147483647) % INPUTS().length];
      for (let n = 0; n < 1500; n++) { const row = [...base], got = holes.map(pick); holes.forEach((i, k) => (row[i] = got[k])); yield one(row, got); } }
  }
}

function show(v, depth = 0) {
  if (v === null || ['string', 'boolean'].includes(typeof v)) return v;
  if (typeof v === 'number') return Number.isFinite(v) && !Object.is(v, -0) ? v : { number: Object.is(v, -0) ? '-0' : String(v) };
  if (typeof v === 'function') return 'function';
  if (typeof v !== 'object') return { [typeof v]: String(v) };
  if (depth > 4) return '...';
  if (Array.isArray(v)) return Array.from(v.slice(0, 200), x => show(x, depth + 1));
  if (types.isDate(v) || types.isRegExp(v) || v instanceof Map || v instanceof Set || types.isTypedArray(v)) return text(v);
  const kind = Object.getPrototypeOf(v)?.constructor?.name ?? 'Object', o = {};
  for (const k of Object.keys(v).sort().slice(0, 200)) if (!/^[_$]/.test(k) || kind === 'Object') o[k] = show(v[k], depth + 1);
  return kind === 'Object' ? o : { [kind]: o, text: String(v) };
}

async function run(at, root, steps, [likely, added, slots], lang = null) {
  let k = 0, title = root.replace(/\|(import|require)\|(?=.)/, '.').replace(/\|.*/, '');
  const fn = title + steps.slice(0, -1).map(s => (typeof s === 'string' ? '.' + s : '()')).join('') + (typeof steps.at(-1) === 'string' ? '.' + steps.at(-1) : '');
  const plan = steps.map(s => {
    if (typeof s === 'string') { title += '.' + s; return s; }
    const a = Object.assign(slots.slice(k, (k += s.length)), { make: s.make });
    title += '(' + a.map(text).join(', ') + ')';
    return a;
  });
  if (lang) title += ` [${lang}]`;
  if (names.has(title)) return;
  names.add(title);
  // A call that keeps running out of time gets no more huge inputs.
  if (slow[fn] >= 2 && added.some(v => weigh(v) === 4 || Math.abs(v) >= 1e6)) return;
  const before = text(slots), write = process.stdout.write;
  let out, said = '';
  process.stdout.write = x => { said += x; return true; };
  process.exit = c => { throw new Error(`process.exit(${c ?? ''})`); };
  try {
    let [obj, self] = await get(root);
    for (const s of plan) {
      if (typeof s === 'string') [obj, self] = [obj[s], obj];
      else [obj, self] = [limited(() => (s.make ? new obj(...s) : obj.apply(self, s))), undefined];
    }
    if (typeof obj?.then === 'function') obj = await Promise.race([obj, new Promise((_, no) => setTimeout(no, 2000, new Error('took over 2 seconds')).unref())]);
    out = show(obj);
    if (said) out = { returned: out, printed: said.slice(0, 2000) };
    if (text(slots) !== before) out = { returned: out, 'inputs after': text(slots) };
  } catch (e) {
    if (e?.code === 'ERR_SCRIPT_EXECUTION_TIMEOUT') { slow[fn] = (slow[fn] ?? 0) + 1; out = { raised: 'TimeoutError', message: 'took over 1 second' }; }
    else out = { raised: e?.constructor?.name ?? typeof e, message: String(e?.message ?? e).split('\n')[0].slice(0, 300) };
  } finally { process.stdout.write = write; process.exit = exit; }
  writeSync(1, JSON.stringify({ case: title, out, fn, lang, at, likely: lang ? Math.max(likely, likely < 0 ? 2 : 0) : likely, in: added.filter(v => typeof v === 'string' || Number.isFinite(v)) }) + '\n');
}
const check = (at, root, ...steps) => todo.push([at, root, steps, /^@@SPEC@@[|/]/.test(root)]);
const exact = (at, root, ...steps) => {
  if (flat(steps).some(v => v === ANY || v === LANG)) throw new Error(`exact() needs real values, not ANY or LANG: ${root} at ${at}`);
  todo.push([at, root, steps, null]);
};
const language = (root, call) => setters.push([root, call]);
const flat = steps => steps.flatMap(s => (typeof s === 'string' ? [] : [...s]));

// One line per different call in the project. The first value says where it is.
@@CALLS@@

process.on('unhandledRejection', () => {});
// Only the package's own calls get nearby values and every language.
for (const [at, root, steps, ours] of todo) for (const one of fill(flat(steps), ours)) await run(at, root, steps, one);
for (const [root, call] of setters.slice(0, 1)) for (const lang of LANGS) {
  try { const [f, self] = await get(root); f.apply(self, call.map(v => (v === LANG ? lang : v))); } catch { continue; }
  for (const [at, target, steps, ours] of todo) { let n = 0; if (ours) for (const one of fill(flat(steps))) if (n++ < 150) await run(at, target, steps, one, lang); else break; }
}
exit(0);
'''


def shown(n, eco):
    """'pkg|import|default.x' as people write it."""
    if eco == "python":
        return n
    m = re.match(r"([^|]*)\|(?:import|require)\|([^()]*)(.*)$", n)
    return (m.group(1) + ("." + m.group(2) if m.group(2) else "") + m.group(3)) if m else n


def words(n):
    return {w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+", n)}


def starter(uses, a, langs, tops):
    """(text of the cases file, how many calls it runs, [(call, place, why it is left out)])"""
    js = a.eco == "npm"
    lines, left, count, setters = [], [], 0, []
    called = set()
    for key, at in sorted(uses.chains.items(), key=lambda kv: (len(kv[0]) == 0, kv[1][0])):
        steps = json.loads(key)
        root = steps[0]
        calls = [s for s in steps if isinstance(s, dict)]
        path = root.split("|")[-1] if js else root.split(".", 1)[-1]
        names = [path] + [s for s in steps[1:] if isinstance(s, str)]
        code = [repr(at[0]), repr(root)]
        why = None
        name = shown(root, a.eco) + "".join("()" if isinstance(s, dict) else "." + s for s in steps[1:])
        if SETTER.match(re.split(r"[.]", names[-1])[-1]) and len(calls) == 1 and calls[0]["args"] and isinstance(steps[-1], dict):
            c = calls[0]
            setters.append(f"language({root!r}, args({', '.join(['LANG', *c['args'][1:], *(f'{k}={v}' for k, v in c['kw'].items())])}))")
            continue
        for s in steps[1:]:
            if isinstance(s, str):
                code.append(repr(s))
                continue
            vals = list(s["args"])
            kw = {k: "LANG" if v == "ANY" and LANG_KEY.match(k) else v for k, v in s["kw"].items()}
            code.append(("made(" if s.get("new") else "args(") + ", ".join(vals + [f"{k}={v}" for k, v in kw.items()]) + ")")
            if s["star"]:
                why = "unpacks a list or dict of arguments"
            if any(re.search(r"[\"'](/|~|\\\\|[a-z][a-z0-9+.-]*://)", v, re.I) for v in [*vals, *kw.values()]):
                why = "uses a path or URL"
        bad = sorted(set().union(*(words(n) for n in names)) & RISKY)
        if bad and calls:
            why = f"'{bad[0]}' may write, send or start something"
        line = f"check({', '.join(code)})" + (";" if js else "")
        if why:
            left.append((name, at[0], why))
            line = ("// " if js else "# ") + f"left out, {why}: {line}"
        elif calls:
            count += 1
            called.add(name)
        lines.append(line)
    body = "\n".join(list(dict.fromkeys(setters))[:1] + lines)
    text = (STARTER_JS if js else STARTER_PY).replace("@@PKG@@", a.package).replace("@@LANGS@@", json.dumps(langs)).replace("@@NAMES@@", json.dumps(sorted(tops))).replace("@@SPEC@@", re.escape(a.package).replace("/", "\\/")).replace("@@CALLS@@", body)
    return text, count, left, len(lines) - len(left)


# ---------------------------------------------------------------- the workbench

NEEDS_PY = r"""
import importlib.metadata as m, json, sys
from pip._vendor.packaging.requirements import Requirement
out = []
for line in json.load(open(sys.argv[1])):
    q = Requirement(line)
    if q.marker and not q.marker.evaluate({"extra": ""}): continue
    try: ok = q.specifier.contains(m.version(q.name), prereleases=True)
    except m.PackageNotFoundError: ok = False
    if not ok: out.append([line, q.name])
print(json.dumps(out))
"""


def project_module(a, name):
    """The project's own copy of an npm package, or None."""
    for d in [*(x / "node_modules" for x in [a.project, *a.project.parents]), *map(Path, a.deps)]:
        if (d / name / "package.json").exists():
            return d / name
    return None


def missing_npm(v, a):
    """Dependencies the version asks for that the project does not have, or has in a version that does not fit."""
    out = {}
    optional = v.data.get("peerDependenciesMeta") or {}
    for k, want in v.deps.items():
        name = k.replace(" (peer)", "")
        if name != k and (optional.get(name) or {}).get("optional") or name.startswith("@types/") or (v.root / "node_modules" / name).exists():
            continue
        d = project_module(a, name)
        try:
            have = json.loads(text_of(d / "package.json")).get("version", "") if d else ""
        except ValueError:
            have = ""
        if not d or a.fetch and npm_fits(have, want) is not True:
            out[name] = want
    return out


def fetch_npm(v, a, temp, tag, seen):
    """Put missing dependencies inside the unpacked version, level by level, with npm pack. No install scripts run."""
    drop = temp / "npm-deps"
    drop.mkdir(exist_ok=True)
    level = [(v.root, missing_npm(v, a))]
    count = 0
    help_ = "Use --old installed, or give a folder that has the dependencies with --deps DIR"
    while level:
        need = {}
        for _, deps in level:
            for n, want in deps.items():
                want = want.strip()
                spec = want[4:] if want.startswith("npm:") else f"{n}@{want or '*'}"
                if not re.fullmatch(r"(@[\w.~-]+/)?[\w.~-]+(@[\w.+^~<>=|* -]+)?", spec):
                    fail(f"{v.label} needs {n} from {want}, which is not a published version. {help_}")
                if spec not in seen:
                    need[spec] = None
        need = list(need)
        for i in range(0, len(need), 40):
            some = need[i:i + 40]
            code, out, err = run(["npm", "pack", *some, "--ignore-scripts", "--json", "--silent", "--pack-destination", str(drop)], drop, timeout=300)
            try:
                rows = json.loads(out)
                rows = rows if isinstance(rows, list) else list(rows.values())
                assert not code and len(rows) == len(some)
            except (ValueError, AssertionError):
                fail(f"could not download the dependencies of {a.package} {v.label} ({', '.join(some[:5])}): {(err.strip() or out.strip())[-300:]}\n{help_}")
            for spec, row in zip(some, rows):
                f = drop / row["filename"].replace("@", "").replace("/", "-")
                d = drop / f.name[:-4]
                seen[spec] = d if d.exists() and not d.is_file() else unpack(f, d)
                if seen[spec] == d:
                    kids = [x for x in d.iterdir() if x.is_dir()]
                    seen[spec] = d if (d / "package.json").exists() else kids[0]
        after = []
        for home, deps in level:
            for n, want in deps.items():
                want = want.strip()
                src = seen[want[4:] if want.startswith("npm:") else f"{n}@{want or '*'}"]
                data = json.loads(text_of(src / "package.json"))
                at, found = home, None
                while True:  # the copy Node would find from this folder
                    p = at / "node_modules" / n / "package.json"
                    if p.exists():
                        found = json.loads(text_of(p)).get("version")
                        break
                    if at == v.root:
                        break
                    at = at.parent
                if found == data.get("version"):
                    continue
                to = (v.root if found is None else home) / "node_modules" / n
                if to.exists():
                    continue
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(str(src), str(to))
                count += 1
                if count > 400:
                    fail(f"{a.package} {v.label} needs over 400 packages. {help_}")
                bundled = {x for k in ("bundleDependencies", "bundledDependencies") for x in (data.get(k) if isinstance(data.get(k), list) else [])}
                after.append((to, {k: str(x) for k, x in (data.get("dependencies") or {}).items() if k not in bundled and not k.startswith("@types/")}))
        level = [x for x in after if x[1]]
    return count


def fetch_python(v, a, env, temp, tag):
    """Folder with the wheels this version needs and the project does not have, or None."""
    job, drop, out_dir = temp / f"needs-{tag}.json", temp / f"wheels-{tag}", temp / f"deps-{tag}"
    lines = []
    for k, want in v.deps.items():
        name, _, marker = k.partition(" ; ")
        lines.append(name + want + (f" ; {marker}" if marker else ""))
    job.write_text(json.dumps(lines))
    code, out, err = run([env.python, "-c", NEEDS_PY, str(job)], temp)
    if code:
        fail(f"could not work out the dependencies of {a.package} {v.label}: {err.strip()[-300:]}")
    need = json.loads(out)
    if not need:
        return None
    drop.mkdir()
    code, out, err = run([env.python, "-m", "pip", "download", "--only-binary", ":all:", "--no-input", "--disable-pip-version-check", "-q", "-d", str(drop),
                          "--", *(x for x, _ in need)], temp, timeout=300)
    if code:
        fail(f"could not download the dependencies of {a.package} {v.label}: {(err.strip() or out.strip())[-400:]}\nUse --old installed, or give a folder that has them with --deps DIR")
    wanted, have = {norm(n) for _, n in need}, {norm(k) for k in env.installed(a.package)["all"] if k}
    for w in sorted(drop.glob("*.whl")):
        n = norm(w.name.split("-")[0])
        if n in wanted or n not in have:
            one = drop / w.stem
            shutil.copytree(str(unpack(w, one)), str(out_dir), dirs_exist_ok=True)
    return str(out_dir)


def lost_module(output, own):
    """A module outside this package that the output says is missing."""
    for m in re.finditer(r"Cannot find (?:module|package) '([^'./][^']*)'|No module named '([^']+)'", output):
        n = "/".join(m.group(1).split("/")[:2 if m.group(1).startswith("@") else 1]) if m.group(1) else m.group(2).split(".")[0]
        if n not in own:
            return n
    return None


class Bench:
    """A temp copy of the project with one version in front of the installed one."""

    def __init__(self, v, a, env, temp, tag):
        self.v, self.a, self.tag, self.temp = v, a, tag, temp
        self.dir = temp / f"project-{tag}"
        a.safe.copy(self.dir, a.files)
        guard = temp / "guard"
        if not guard.exists():
            guard.mkdir()
            (guard / "sitecustomize.py").write_text(SITE_PY)
            run_dir = temp / "tool"
            run_dir.mkdir()
            for n, t in (("run.py", RUN_PY), ("probe.py", PROBE_PY), ("probe.mjs", PROBE_JS), ("guard.cjs", GUARD_JS)):
                (run_dir / n).write_text(t)
        self.tool = temp / "tool"
        e = {**a.safe.env(self.dir), "PYTHONHASHSEED": "0"}
        if a.eco == "python":
            e["PYTHONPATH"] = os.pathsep.join([str(guard), str(v.path), str(self.dir), str(self.dir / "src"), *([v.extra] if getattr(v, "extra", None) else []), *a.deps, e["PYTHONPATH"]])
            e["PATH"] = os.pathsep.join([str(Path(os.path.abspath(env.python)).parent), e.get("PATH", "")])
            e["NOBLUFF_PKG"] = ",".join(sorted(v.names))
        else:
            self.link_modules()
            e["NODE_OPTIONS"] = (e.get("NODE_OPTIONS", "") + f" --require {json.dumps(str(self.tool / 'guard.cjs'))}").strip()
            e["NOBLUFF_PKG"] = a.package
        self.env, self.python = e, env.python

    def link_modules(self):
        nm = self.dir / "node_modules"
        nm.mkdir()
        (nm / ".bin").mkdir()
        roots = [d / "node_modules" for d in [self.a.project, *self.a.project.parents] if (d / "node_modules").is_dir()] + [Path(d) for d in self.a.deps]

        def link(src, dst):
            if not (dst.exists() or dst.is_symlink()):
                real, project = src.resolve(), self.a.project
                if src.is_symlink() and project in real.parents and "node_modules" not in real.relative_to(project).parts:
                    real = self.dir / real.relative_to(project)  # a workspace package: use the copy, not the live code
                dst.symlink_to(real, target_is_directory=src.is_dir())
        target = nm / self.a.package
        target.parent.mkdir(exist_ok=True)
        copy_tree(self.v.root, target, {".git"})
        b = self.v.data.get("bin")
        for n, f in (b.items() if isinstance(b, dict) else [(self.a.package.split("/")[-1], b)] if b else []):
            if (target / f).is_file():
                (target / f).chmod(0o755)
                (nm / ".bin" / n).symlink_to(target / f)
        for r in roots:
            for x in r.iterdir():
                if x.name.startswith("@") or x.name == ".bin":
                    (nm / x.name).mkdir(exist_ok=True)
                    for y in x.iterdir():
                        link(y, nm / x.name / y.name)
                elif not x.name.startswith("."):
                    link(x, nm / x.name)

    def clean_env(self):
        """The cases run new code nobody has read yet, so keep secrets away from it."""
        return {k: v for k, v in self.env.items() if k not in self.a.safe.keep}

    def probe(self, uses):
        names = {n: [c["shape"] for c in u["calls"] if not c["shape"]["star"]] for n, u in uses.names.items()}
        job, out = self.temp / f"probe-{self.tag}.json", self.temp / f"probe-{self.tag}-out.json"
        job.write_text(json.dumps({"names": names, "pkgs": sorted(self.v.names) if self.a.eco == "python" else [], "pkg": self.a.package}))
        if self.a.eco == "python":
            cmd = [self.python, str(self.tool / "probe.py"), str(job), str(out)]
        else:
            shutil.copy(str(self.tool / "probe.mjs"), str(self.dir / "_nobluff_probe.mjs"))
            cmd = ["node", str(self.dir / "_nobluff_probe.mjs"), str(job), str(out)]
        code, o, e = run(cmd, self.dir, self.clean_env(), self.a.timeout)
        self.a.unset.update(self.a.safe.missing(o, e, text_of(out)))
        if not out.exists():
            return None, "timed out" if code is None else (e or o).strip()[-600:]
        d = json.loads(out.read_text())
        for n, f in d["where"].items():
            if f and not os.path.realpath(f).startswith(os.path.realpath(str(self.v.root)) + os.sep):
                return None, f"import {n} loaded {f}, not the copy under test"
        return d["names"], None

    def cases(self, script, tag):
        """(results by case, warnings, problem, finished)"""
        out, warn = self.temp / f"cases-{tag}.txt", self.temp / f"warn-{tag}.txt"
        env = {**self.clean_env(), "NOBLUFF_WARN": str(warn), "NOBLUFF_OFFLINE": "1"}
        f = self.dir / f"_nobluff_cases{script.suffix}"
        shutil.copyfile(str(script), str(f))
        cmd = ([self.python, str(self.tool / "run.py")] if script.suffix == ".py" else ["node"]) + [str(f)]
        code, said, err = run(cmd, self.dir, env, self.a.timeout, out=out)
        self.a.unset.update(self.a.safe.missing(said, err))
        res, why, order = {}, None, []
        for n, line in enumerate(text_of(out).splitlines(), 1):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
                k, _ = str(d["case"]), d["out"]
            except (ValueError, KeyError, TypeError):
                if code is not None:
                    why = why or f"line {n} is not {{\"case\": ..., \"out\": ...}}: {line[:120]}"
                continue
            if k in res:
                why = why or f"case name used twice: {k}"
            res[k] = d
            order.append(k)
        if code is None:
            why = f"did not finish in {self.a.timeout} seconds; last case done: {order[-1][:120] if order else 'none'}"
        elif code:
            why = f"cases stopped with exit {code} after {order[-1][:120] if order else 'no cases'}: {err.strip()[-500:]}"
        warned = [tuple(json.loads(x)) for x in text_of(warn).splitlines()]
        return res, warned, why, code is not None

    def tests(self, command):
        log = self.temp / f"loaded-{self.tag}.txt"
        if log.exists():
            log.unlink()
        code, o, e = run(self.a.safe.rewrite(command, self.dir), self.dir, {**self.env, "NOBLUFF_LOG": str(log)}, self.a.test_timeout)
        self.a.unset.update(self.a.safe.missing(o, e))
        inside = str(self.v.path if self.a.eco == "python" else self.dir / "node_modules" / self.a.package)
        seen = [os.path.realpath(x) for x in text_of(log).splitlines()]
        loaded = "yes" if any(x.startswith(os.path.realpath(inside) + os.sep) for x in seen) else "other" if seen else "no"
        return code, (o + e).strip(), loaded


# ---------------------------------------------------------------- findings

class Findings:
    def __init__(self, expect):
        self.items, self.expect = [], expect

    def add(self, level, title, detail="", at=(), key="", rank=5, hidden=False):
        meant = level in ("broken", "changed") and any(e.search(f"{title} {key}") for e in self.expect)
        self.items.append({"level": "expected" if meant else level, "title": title, "detail": detail, "at": list(at), "rank": rank if isinstance(rank, tuple) else (0, rank), "hidden": hidden})

    def of(self, lv):
        return sorted((f for f in self.items if f["level"] == lv), key=lambda f: f["rank"])


def compare_names(old, new, uses, F, a, holes, built):
    """Look at each name the project uses in both versions. Returns names that are gone."""
    gone = set()
    broken_import = {}
    for n, u in uses.names.items():
        if u["kinds"] == {"type"}:
            continue
        if (new.get(n) or {}).get("unbuilt") and not built:
            gone.add(n)
            continue
        x, y, s = old.get(n) or {}, new.get(n) or {}, shown(n, a.eco)
        if x.get("ok") is False and y.get("ok") is True:
            holes.append(f"{s}: not in the old version, so there is nothing to compare it with")
        if x.get("ok") is not True:
            if x.get("ok") in (False, "error") and "call" in u["kinds"] and y.get("ok") is not True:
                holes.append(f"{s}: not found in the old version either ({x.get('error', '')[:120]})")
            continue
        if y.get("ok") is False:
            if not any(n.startswith(g + ".") for g in gone):
                F.add("broken", f"{s} is gone", y.get("error", ""), u["at"], s, 0)
            gone.add(n)
            continue
        if y.get("ok") == "error":
            broken_import.setdefault(y["error"], (y, []))[1].extend(u["at"])
            gone.add(n)
            continue
        if x.get("callable") and "callable" in y and not y["callable"] and "call" in u["kinds"]:
            F.add("broken", f"{s} can no longer be called", f"was a {x['kind']}, now a {y['kind']}", u["at"], s, 0)
            continue
        plain = [c for c in u["calls"] if not c["shape"]["star"]]
        for c, was, now in zip(plain, x.get("calls", []), y.get("calls", [])):
            if was is None and now:
                F.add("broken", f"{s}: this call no longer fits", now, [c["at"]], s, 0)
            elif was is None and now is None:
                k = c["shape"]["n"]
                named = lambda r: [p[0] for p in r["params"] if p[1] in (0, 1)]
                p, q = named(x)[:k], named(y)[:k]
                moved = [f"argument {i + 1} was '{b}' and is now '{e}'" for i, (b, e) in enumerate(zip(p, q)) if b != e]
                if moved:
                    F.add("check", f"{s}: {'; '.join(moved)}", "the call still runs, so a swapped meaning would be silent", [c["at"]], s, 1)
                passed = set(p) | set(c["shape"]["kw"])
                before = {p[0]: p[2] for p in x["params"]}
                for name, _, d in y["params"]:
                    if name in before and before[name] is not None and d is not None and d != before[name] and name not in passed:
                        F.add("check", f"{s}: default of '{name}' changed from {before[name]} to {d}", "this call leaves it out", [c["at"]], s, 2)
        extra = [w for w in y.get("warn", []) if w not in x.get("warn", [])]
        if extra or y.get("says") and not x.get("says"):
            F.add("deprecated", f"{s} is newly deprecated", extra[0][1] if extra else "its source now mentions a deprecation; read it", u["at"], s)
    for err, (y, at) in broken_import.items():
        at = list(dict.fromkeys(at))
        if y.get("outside"):
            holes.append(f"the new version can't be imported here: {err}")
            F.add("check", "the new version needs something that is not here", f"{err}. Give its folder with --deps, or build the package first", at, "", 0)
        else:
            F.add("broken", "importing the new version fails", err, at, "import", 0)
    return gone


def api_items(a, old, new, temp):
    """Findings from api-diff, or (None, reason)."""
    tool = Path(__file__).resolve().parent.parent.parent / "api-diff" / "scripts" / "apidiff.py"
    if not tool.is_file():
        return None, "api-diff is not next to this skill; only the names in use were compared"
    repo = temp / "api"
    repo.mkdir()
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.com", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", "-c", "core.hooksPath=/dev/null"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    if run([*git, "init", "-q"], repo, env)[0]:
        return None, "git is not available, so unused names were not compared"
    for v in (old, new):
        for x in repo.iterdir():
            if x.name != ".git":
                shutil.rmtree(str(x)) if x.is_dir() else x.unlink()
        if a.eco == "python":
            for n in {n.split(".")[0] for n in v.names}:
                if (v.path / n).is_dir():
                    copy_tree(v.path / n, repo / n, {"__pycache__"})
                elif (v.path / f"{n}.py").exists():
                    shutil.copyfile(str(v.path / f"{n}.py"), str(repo / f"{n}.py"))
        else:
            for rel, f in v.files():
                if rel == "package.json" or rel.endswith((".d.ts", ".d.mts", ".d.cts")):
                    rel = re.sub(r"\.d\.[mc]ts$", ".d.ts", rel)
                    if (repo / rel).exists():
                        continue
                    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(str(f), str(repo / rel))
        run([*git, "add", "-A", "-f"], repo, env)
        run([*git, "commit", "-q", "--allow-empty", "-m", v.label], repo, env)
    code, out, err = run([sys.executable, str(tool), "--old", "HEAD~1", "--new", "HEAD", "--json"], repo, env, 90)
    try:
        return json.loads(out), None
    except ValueError:
        why = "it took too long" if code is None else (err.strip().splitlines() or ["no output"])[-1][:200]
        return None, f"api-diff could not compare the full interface: {why}"


def sort_api(data, uses, probes, F, a, gone, foot):
    """api-diff reads code; the run-time check is firmer. Use this for what the run could not settle."""
    flat = {re.sub(r"\(\)", "", shown(n, a.eco)): n for n in uses.names}
    old, new = probes
    spots = {}
    for n in uses.names:
        r = (old or {}).get(n) or {}
        if r.get("file") and r.get("line"):
            spots[f"{Path(r['file']).name}:{r['line']}"] = n
    unused = []
    last = {n.rsplit(".", 1)[-1].split("|")[-1]: n for n in uses.names}
    flags = " ".join(c for _, c in uses.commands)
    for i in data["findings"]:
        if i["level"] == "added" or "minimum Node" in i["message"] or "installed command" in i["message"]:
            continue
        names = [re.sub(r"\(\)", "", x) for x in [i["name"], *i["also"]]]
        hit = next((flat[x] for x in names if x in flat), None)
        if not hit and i["old"] and i["name"].endswith("()"):
            hit = spots.get(i["old"].rsplit("/", 1)[-1])
        if not hit and " removed" in i["message"] and "parameter" not in i["message"]:
            hit = next((n for f, n in flat.items() if any(f.startswith(x + ".") for x in names)), None)
        base = next((e for e in uses.extends if any(x.startswith(shown(e, a.eco) + ".") for x in names)), None)
        if a.eco == "npm" and not hit:
            w = names[0].split(" ")[-1] if " " in names[0] else None
            sub = re.search(r"export '\./([^']+)'", i["message"])
            whole = names[0] in (a.package, "package.json") and not sub
            hit = last.get(w) if w else next((n for n in uses.names if sub and n.split("|")[0] == f"{a.package}/{sub.group(1)}"), None) if sub else "" if whole else None
            if whole:
                F.add("check", f"package.json: {i['message']}", "", [], i["message"], 3)
                continue
        flag = re.search(r"--[\w-]+", i["message"])
        if flag and re.search(re.escape(flag.group()) + r"(?![\w-])", flags):
            F.add("check", f"command option {flag.group()}: {i['message']}", f"new: {i['new']}", [w for w, c in uses.commands if flag.group() in c], i["name"], 1)
            continue
        if base:
            F.add("check", f"{i['name']}: {i['message']}", "your code extends this class", uses.names[base]["at"], i["name"], 1)
            continue
        if not hit:
            if i["level"] == "breaking":
                unused.append(f"{i['name']}: {i['message'][:110]}")
            continue
        u = uses.names[hit]
        if hit in gone or any(hit.startswith(g) for g in gone):
            continue
        settled = new and (new.get(hit) or {}).get("ok") is True and (new[hit].get("params") is not None or " removed" in i["message"] and "parameter" not in i["message"])
        if settled and u["kinds"] <= {"call", "import", "type"} and not any(c["shape"]["star"] for c in u["calls"]):
            foot.append(f"{i['name']}: {i['message'][:110]} (your calls still fit)")
            continue
        F.add("broken" if i["level"] == "breaking" and (not new or u["kinds"] == {"type"}) else "check", f"{i['name']}: {i['message']}", f"new: {i['new']}", u["at"], i["name"], 2)
    if unused:
        foot.append(f"{len(unused)} breaking change(s) in names this project does not use: " + "; ".join(unused if a.all else unused[:3]) + (f"; and {len(unused) - 3} more (--all)" if len(unused) > 3 and not a.all else ""))


def raised(o):
    if isinstance(o, dict) and "raised" in o:
        return o["raised"]
    m = re.match(r"([A-Z]\w*(?:Error|Exception|Exit|Warning)):", o) if isinstance(o, str) else None
    return m.group(1) if m else None


def readings(o):
    """Every value the one number in a result could mean. 1.234 may be 1234 or 1.234; the first reading is the whole number."""
    if isinstance(o, (int, float)) and not isinstance(o, bool):
        return [float(o)]
    m = re.findall(r"-?\d(?:[\d.,'\u00a0\u202f\u2019]*\d)?", o) if isinstance(o, str) else []
    if len(m) != 1:
        return []
    s = m[0]
    seps = re.findall(r"\D", s.lstrip("-"))
    whole = re.sub(r"[^\d-]", "", s)
    if not seps:
        return [float(whole)]
    i = s.rfind(seps[-1])
    point = re.sub(r"[^\d-]", "", s[:i]) + "." + s[i + 1:]
    if len(s) - 1 - i != 3 or len(set(seps)) > 1:
        return [float(point)]
    return [float(whole), float(point)] if len(seps) == 1 else [float(whole)]


def number(o):
    return (readings(o) or [None])[0]


def outline(o):
    if isinstance(o, str):
        return f"text of length {len(o)}"
    if isinstance(o, list):
        return f"list of length {len(o)}"
    return o if raised(o) else None


def same_size(out, inputs):
    return any(abs(x - y) <= max(abs(y) / 100, 0.005) for i in inputs for y in readings(i) for x in readings(out))


TEST_FILE = re.compile(r"(?i)(^|/)(tests?|__tests__|spec)/|(^|/)(test_|conftest)|_test\.|\.(test|spec)\.")


def compare_cases(old, new, shaky, uses, F, a, notes, absent, hid):
    groups, words_only = {}, []
    where = {}
    for n, u in uses.names.items():
        where.setdefault(shown(n, a.eco), []).extend(u["at"])
    for k, d in old.items():
        if k in shaky:
            continue
        if k not in new:
            groups.setdefault(("changed", str(d.get("fn")), "missing case"), []).append(k)
            continue
        o, n = d["out"], new[k]["out"]
        if json.dumps(o, sort_keys=True) == json.dumps(n, sort_keys=True):
            continue
        r, s = raised(o), raised(n)
        fn = d.get("fn") or re.split(r"[ =:#(]", k)[0]
        if fn in absent:
            continue
        if r and r == s:
            words_only.append(k)
            continue
        shape = lambda v: re.sub(r"\d+([.,]\d+)*", "N", json.dumps(v))[:70]
        if "TimeoutError" in (r, s):
            key = ("error", fn, f"{r or 'none'} to {s or 'none'}")
        elif s and not r:
            key = ("raises", fn, s)
        elif r and not s:
            key = ("accepts", fn, r)
        elif r and s:
            key = ("error", fn, f"{r} to {s}")
        else:
            x, y = number(o), number(n)
            ratio = y / x if x and y else None
            ten = next((t for t in (10, 100, 1000, 10**4, 10**5, 10**6) for q in (ratio, 1 / ratio) if abs(q - t) < t * 0.01), None) if ratio and ratio > 0 else None
            if ten:
                was, now, way = same_size(o, d.get("in", [])), same_size(n, d.get("in", [])), "large" if ratio > 1 else "small"
                if was and not now:
                    key = ("size", fn, f"a number came out {ten:,} times too {way}", d.get("lang"))
                elif now and not was:
                    key = ("fixed", fn, f"a number is {ten:,} times {way}r; the new one matches the input, so the old one looks wrong", d.get("lang"))
                else:
                    key = ("size", fn, f"a number is {ten:,} times {way}r than before; check which one is right", d.get("lang"))
            else:
                key = ("changed", fn, shape(o), shape(n))
        groups.setdefault(key, []).append(k)
    rank = {"size": 0, "raises": 0, "changed": 1, "fixed": 2, "accepts": 3, "error": 4}
    likely = lambda k: old[k].get("likely", -1 if a.cases else 2)
    tier = lambda ks: max(0, min(map(likely, ks)) - 1) + (min(map(likely, ks)) >= 0)
    more = {}
    for key, ks in sorted(groups.items(), key=lambda g: (tier(g[1]), rank[g[0][0]], len(g[1]))):
        kind, fn = key[0], key[1]
        ks.sort(key=lambda k: (likely(k), len(k)))
        k = ks[0]
        n, cases = more.get((kind, fn), (0, 0))
        hidden = n >= 3 and kind != "size" and not a.all
        more[kind, fn] = (n + 1, cases + len(ks) * hidden)
        view = lambda d: json.dumps(d["out"], ensure_ascii=False)[:240] if d else "(missing)"
        langs = sorted({old[x].get("lang") for x in ks if old[x].get("lang")})
        title = {"size": f"{fn}: {key[2]}", "fixed": f"{fn}: {key[2]}", "raises": f"{fn} now raises {key[2]}", "changed": f"{fn} gives a different result",
                 "accepts": f"{fn} no longer raises {key[2]}", "error": f"{fn} raises a different error, {key[2]}"}[kind]
        detail = f"{k[:200]}\n  old: {view(old[k])}\n  new: {view(new.get(k))}"
        if len(ks) > 1:
            rest = ks[1:] if a.all else ks[1:4]
            detail += f"\n  {len(ks) - 1} similar: " + ", ".join(x[:80] for x in rest) + (f" and {len(ks) - 1 - len(rest)} more (--all lists them)" if len(ks) - 1 > len(rest) else "")
        if langs:
            cut = langs if a.all else langs[:8]
            detail += f"\n  languages: {', '.join(cut)}" + (f" and {len(langs) - len(cut)} more" if len(langs) > len(cut) else "")
        at = where.get(fn) or [x for x in [old[k].get("at")] if x]
        if likely(k) == -1:
            made = old[k].get("at", "")
            detail += "\n  " + ("this exact input is in your cases file" if a.cases else f"a test makes this call as written, at {made}" if TEST_FILE.search(made)
                                else f"the project makes this call as written, at {made}")
        elif likely(k) == 4:
            detail += "\n  an input users rarely send"
        soft = kind in ("accepts", "error")
        F.add("check" if soft else "changed", title, detail, at, k, (tier(ks) + soft, rank[kind], len(ks)), hidden)
    for (kind, fn), (n, cases) in more.items():
        if cases:
            hid.append(f"{n - 3} more kinds of difference in {fn} ({cases} cases)")
    if words_only:
        if a.all:
            notes.append("same error, different words: " + ", ".join(k[:100] for k in words_only))
        else:
            hid.append(f"{len(words_only)} case(s) that raise the same error with different words")


def meta_diff(old, new, uses, F, a, env, notes):
    if a.eco == "python":
        here, word = env.version, "Python"
        p, _ = toml_bits(text_of(a.project / "pyproject.toml"))
        mine = p.get("requires-python")
    else:
        here, word = a.node, "Node"
        try:
            mine = (json.loads(text_of(a.project / "package.json")).get("engines") or {}).get("node")
        except (ValueError, AttributeError):
            mine = None
    node = a.eco == "npm"
    lo, hi = floor(old.needs_lang, node), floor(new.needs_lang, node)
    if hi and hi > (lo or ()):
        said = f"{word} {'.'.join(map(str, hi))} or later (was {old.needs_lang or 'not stated'})"
        if release(here) < hi:
            F.add("broken", f"the new version needs {said}", f"this machine runs {here}", [], word, 0)
        else:
            m = floor(mine, node)
            F.add("check", f"the new version needs {said}", f"your project says it supports {mine}" if m and m < hi else f"check production and CI; here it is {here}", [], word, 0 if m and m < hi else 3)
    if not old.meta_read or not new.meta_read:
        notes.append("dependencies are set in setup.py or built on install, so they were not compared")
        return
    have = {norm(k): v for k, v in (env.installed(a.package)["all"] if a.eco == "python" else {}).items() if k}
    pins = {}
    if a.eco == "python":
        for f in walk(a.project):
            if re.match(r"(?i)^.*requirements.*\.(txt|in)$", f.name):
                for n, line in enumerate(text_of(f).splitlines(), 1):
                    q = requirement(line) if not line.lstrip().startswith(("#", "-")) else None
                    m = q and re.fullmatch(r"==([\w.]+)", q[2])
                    if m:
                        pins[q[0]] = (m.group(1), f"{f.relative_to(a.project).as_posix()}:{n}")
    loose = []
    for k in sorted(set(old.deps) | set(new.deps)):
        x, y = old.deps.get(k), new.deps.get(k)
        if x == y:
            continue
        if y is None:
            F.add("check", f"no longer depends on {k}", "if your code imports it, list it yourself", [], k, 4)
            continue
        base = k.split(" ;")[0].replace(" (peer)", "")
        pin = pins.get(base)
        if pin and ";" not in k and fits(pin[0], y) is False:
            F.add("broken", f"needs {base} {y}, but the project pins {pin[0]}", "installing both will fail", [pin[1]], base, 0)
            continue
        tight = x is None or (floor(y, node) or ()) > (floor(x, node) or ()) or ("<" in y and "<" not in x) or ("==" in y and "==" not in x)
        if not tight:
            loose.append(f"{k} {x or 'any'} to {y or 'any'}")
            continue
        why = "" if base not in have or ";" in k else f"installed here: {have[base]}" + ("" if fits(have[base], y) is not False else ", which does not fit; the runs below used it anyway")
        F.add("check", (f"new dependency: {k} {y}" if x is None else f"dependency tightened: {k} {x or 'any'} to {y or 'any'}").strip(), why, [], k, 3)
    if loose:
        notes.append("dependency ranges changed without a higher minimum: " + "; ".join(loose if a.all else loose[:4]) + (f"; and {len(loose) - 4} more (--all)" if len(loose) > 4 and not a.all else ""))
    if node:
        for k, v in new.scripts.items():
            if old.scripts.get(k) != v:
                F.add("check", f"{'new' if k not in old.scripts else 'changed'} {k} script runs on install", v[:200], [], k, 0)
    for at, c in uses.commands:
        name = next((x for x in old.commands if re.match(re.escape(x) + r"(\s|$|[\"'`)])", c)), None)
        if name and name not in new.commands:
            F.add("broken", f"the command '{name}' is gone", c[:120], [at], name, 0)


def changelog_text(a, old, new):
    """Lines only the new version's changelog has, or None."""
    if a.changelog:
        return Path(a.changelog).name, [(n, x) for n, x in enumerate(text_of(Path(a.changelog)).splitlines(), 1)]
    f = new.changelog()
    if not f:
        return None, None
    was = old.changelog()
    seen = set(text_of(was).splitlines()) if was else set()
    return f.name, [(n, x) for n, x in enumerate(text_of(f).splitlines(), 1) if x not in seen]


# ---------------------------------------------------------------- main

def ran_nothing(out):
    """A test command that says it ran no tests, whatever its exit code was."""
    return bool(re.search(r"\bno tests (?:ran|found|were (?:run|found|executed))|\bRan 0 tests\b|\bcollected 0 items\b|\[no test files\]|\b0 passing\b|\bno tests to run\b", out, re.I)
                and not re.search(r"\b[1-9]\d* (?:passed|failed|passing|failing)\b|\bRan [1-9]\d* tests?\b|^ok\s+\S+\s+(?!.*no tests to run)|^--- (?:PASS|FAIL)", out, re.M))


def places(at, n=4):
    at = list(dict.fromkeys(at))
    return ", ".join(at[:n]) + (f" and {len(at) - n} more" if len(at) > n else "")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("package", help="name on PyPI or npm")
    ap.add_argument("--old", required=True, metavar="VERSION", help="the version you run today")
    ap.add_argument("--new", required=True, metavar="VERSION", help="the version you want")
    ap.add_argument("--project", default=".", help="project folder (default: here)")
    ap.add_argument("--eco", choices=("python", "npm"), help="kind of package (default: worked out from the project)")
    ap.add_argument("--import-name", action="append", default=[], metavar="NAME", help="name used in import, if it can't be worked out")
    ap.add_argument("--fetch", action="store_true", help="allow downloads from PyPI or npm, without running install scripts")
    ap.add_argument("--write-cases", metavar="FILE", help="save the generated cases there for editing, then stop")
    ap.add_argument("--cases", metavar="FILE", help="run this cases file (.py, .js, .mjs) instead of the generated one")
    ap.add_argument("--test", metavar="COMMAND", help="the project's test command, run on both versions in a temp copy")
    ap.add_argument("--deps", action="append", default=[], metavar="DIR", help="extra folder with dependencies the new version needs")
    ap.add_argument("--python", metavar="PATH", help="Python to run on (default: the project's .venv, else this one)")
    ap.add_argument("--changelog", metavar="FILE", help="release notes to search for each finding")
    ap.add_argument("--expect", action="append", default=[], metavar="REGEX", help="a finding the user has accepted, matched on its title and case name")
    ap.add_argument("--all", action="store_true", help="hide nothing: every kind of difference and every similar case")
    ap.add_argument("--show", type=int, default=15, help="most findings to print per section (default 15)")
    ap.add_argument("--timeout", type=int, default=120, help="seconds for each run of the cases")
    ap.add_argument("--test-timeout", type=int, default=900, help="seconds for each run of the tests")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    Safety.options(ap)
    a = ap.parse_args()
    a.project = Path(a.project).resolve()
    a.all = a.all or a.json
    a.show = 10**9 if a.all else a.show
    a.extras = set()
    if not a.project.is_dir():
        fail(f"no such project folder: {a.project}")
    if not re.fullmatch(r"(@[a-z0-9~][\w.~-]*/)?[A-Za-z0-9~][\w.~-]*", a.package):
        fail(f"not a package name: {a.package}")
    try:
        expect = [re.compile(e) for e in a.expect]
    except re.error as e:
        fail(f"bad --expect pattern: {e}")
    if not a.eco:
        js, py = (a.project / "package.json").exists(), any((a.project / f).exists() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile"))
        a.eco = "npm" if a.package.startswith("@") or js and not py else "python" if py or not js else fail("this project has both Python and npm files; add --eco python or --eco npm")
    a.deps = [str(Path(d).resolve()) for d in a.deps]
    for d in a.deps + [x for x in (a.changelog, a.cases) if x]:
        if not Path(d).exists():
            fail(f"no such file or folder: {d}")
    if a.cases and Path(a.cases).suffix not in ((".py",) if a.eco == "python" else (".js", ".mjs", ".cjs")):
        fail("cases must be a .py file for a Python package, or .js, .mjs or .cjs for npm")
    if a.eco == "npm":
        code, out, err = run(["node", "--version"], a.project)
        if code:
            fail("node is not installed")
        a.node = out.strip().lstrip("v")

    a.safe, a.unset = Safety(a.project, a, fail), set()
    with a.safe.temp("upgrade-") as temp:
        env = Env(a.project, a.python, temp)
        result = check(a, temp, env, expect)
    if result is None:
        return
    code, text, data = result
    print(json.dumps(data, indent=1, ensure_ascii=False) if a.json else text)
    sys.exit(code)


def check(a, temp, env, expect):
    lim = lambda n: 10**9 if a.all else n
    old, new = (Version(get(s, a, env, temp / tag), s, a, env) for s, tag in ((a.old, "old"), (a.new, "new")))
    sums = [{r: p.read_bytes() for r, p in v.files()} for v in (old, new)]
    if sums[0] == sums[1]:
        fail(f"{a.old} and {a.new} hold the same files, so there is nothing to compare")
    del sums
    names = sorted(old.names | new.names) if a.eco == "python" else []
    uses = scan(a, names, old.commands | new.commands)
    if a.extras and a.eco == "python":
        for v in (old, new):
            v.deps, v.commands = {}, set()
            v.python(a)
    if not uses.code_files and not uses.commands:
        fail(f"found no {'Python' if a.eco == 'python' else 'JavaScript or TypeScript'} files in {a.project}")
    if not uses.names and not uses.commands and not uses.config:
        fail(f"the project does not import or run {a.package}" + (f" (looked for {', '.join(names)})" if names else "") + ", so there is nothing to check. It may come in through another package")

    langs = sorted(old.languages() & new.languages())
    text, count, left, runnable = starter(uses, a, langs or LANGS, {n.split(".")[0] for n in names})
    if a.write_cases:
        f = Path(a.write_cases)
        if f.exists():
            fail(f"{f} already exists; choose another name or delete it")
        full = os.path.abspath(str(f))
        if ".nobluff" in Path(full).parts:
            a.safe.state(full)
        if f.is_symlink() or Safety.under(full, str(a.project)) and not Safety.under(os.path.realpath(full), str(a.project)):
            fail(f"{f} is a link or leads outside the project; choose another name")
        if f.suffix != (".py" if a.eco == "python" else ".mjs"):
            fail(f"name the cases file with {'.py' if a.eco == 'python' else '.mjs'} at the end")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        print(f"wrote {f}: {count} call(s) to run, {len(left)} left out as comments. Edit it, then run again with --cases {f}")
        return None

    F, foot, notes, holes, hid = Findings(expect), [], list(dict.fromkeys(uses.notes)), [], []
    meta_diff(old, new, uses, F, a, env, notes)
    dim = False
    for v, tag in ((old, "old"), (new, "new")):
        if v.gaps:
            words_too = any("translations" in g for g in v.gaps)
            dim = dim or words_too and "\nlanguage(" in text
            holes.append(f"the {tag} files ({v.spec}) are source, not a built package. Missing: {'; '.join(v.gaps[:lim(5)])}. Differences in these can't show, or can look like real ones"
                         + (". Every language may fall back to English" if words_too else "")
                         + (". Use a wheel, or a version number with --fetch" if a.eco == "python" else ". Use a packed npm tarball, or a version number with --fetch"))
    if a.fetch or a.eco == "npm":
        got, seen = [], {}
        for v, tag, spec in ((old, "old", a.old), (new, "new", a.new)):
            if v.types_only or spec == "installed":
                continue
            if a.eco == "npm" and not a.fetch:
                v.missing = sorted(missing_npm(v, a))
            elif a.eco == "npm":
                n = fetch_npm(v, a, temp, tag, seen)
                got += [f"{n} for {v.label}"] if n else []
            else:
                v.extra = fetch_python(v, a, env, temp, tag)
                got += [f"{len(list((temp / f'wheels-{tag}').glob('*.whl')))} for {v.label}"] if v.extra else []
        if got:
            notes.append(f"dependencies downloaded to the temp folder: {', '.join(got)}. They are the newest that fit, maybe not the ones you run")
    types_only = old.types_only and new.types_only
    if not types_only:
        # link_modules builds node_modules itself, around the version being tried
        a.files = [e for e in a.safe.survey() if not (e[0] == "deps" and Path(e[1]).name == "node_modules")]
        a.safe.check_size([(a.files, 2)])
    benches = [] if types_only else [Bench(v, a, env, temp, tag) for v, tag in ((old, "old"), (new, "new"))]
    probes = []
    for b in benches:
        p, why = b.probe(uses)
        if p is None:
            if b is benches[0]:
                fail(f"the old version could not be loaded: {why}")
            holes.append(f"the new version could not be loaded: {why}")
        lost = sorted({x["unbuilt"] for x in (p or {}).values() if x.get("unbuilt")}) if not b.v.built else []
        if lost and b is benches[0]:
            fail(f"the old version ({a.old}) is source that isn't built: it needs {', '.join(lost)}, which the build creates. Use a wheel, or a version number with --fetch")
        if lost:
            holes.append(f"the new version ({a.new}) is source that isn't built: it needs {', '.join(lost)}, which the build creates. Use a wheel, or a version number with --fetch")
        elif p is not None and b is benches[0] and uses.names and all(r.get("ok") in ("error", False) for n, r in p.items() if n and uses.names[n]["kinds"] != {"type"}) and any(u["kinds"] != {"type"} for u in uses.names.values()):
            e = next(r["error"] for r in p.values() if r.get("error"))
            if b.v.missing or lost_module(e, {a.package, *names}):
                fail(f"the old version needs {', '.join(b.v.missing) or lost_module(e, {a.package, *names})}, which is not here: {e}\nUse --old installed, add --fetch to download it to the temp folder, or give a folder that has it with --deps DIR")
            fail(f"the old version can't be imported here: {e}\nGive missing dependencies with --deps, use --python, or give a built package (wheel or npm tarball) instead of source")
        probes.append(p)
    if types_only:
        probes = [None, None]
    gone = compare_names(probes[0], probes[1], uses, F, a, holes, new.built) if probes[1] is not None else set()
    loads = [x for n, x in (probes[1] or {}).items() if n and uses.names[n]["kinds"] != {"type"}]
    dead = bool(loads) and all(x.get("unbuilt") and not new.built or x.get("ok") == "error" and x.get("outside") for x in loads)
    if dead:
        holes.append("the new version can't run here, so no cases or tests were run on it")
    api, why = api_items(a, old, new, temp)
    if api:
        sort_api(api, uses, probes, F, a, gone, foot)
        notes += [f"api-diff did not read {x}" for x in api["unread"][:lim(3)]]
    else:
        notes.append(why)

    ran = good = made = 0
    by_shape = []
    dull = []
    if (a.cases or runnable) and not dead and not types_only:
        script = Path(a.cases).resolve() if a.cases else temp / ("cases.py" if a.eco == "python" else "cases.mjs")
        if not a.cases:
            script.write_text(text, encoding="utf-8")
        x, w0, why0, _ = benches[0].cases(script, "old")
        again = benches[0].cases(script, "again")[0] if not why0 else {}
        if why0 or not x:
            holes.append(f"cases on the old version: {why0 or 'no cases were printed'}")
        else:
            y, w1, why1, finished = benches[1].cases(script, "new")
            key = lambda d: json.dumps(d["out"], sort_keys=True) if d else None
            shaky = {k for k in x if key(x[k]) != key(again.get(k))}
            if why1 and not finished:
                F.add("broken", "the new version did not finish the cases", why1, [], "timeout", 0)
                x = {k: v for k, v in x.items() if k in y}
            elif why1:
                holes.append(f"cases on the new version: {why1}")
                x = {k: v for k, v in x.items() if k in y}
            absent = {shown(n, a.eco) + "()" * bool(u["calls"]) for n, u in uses.names.items() if n in gone or probes[0].get(n, {}).get("ok") is False}
            absent |= {n.replace("()", "") for n in absent}
            for k in list(shaky):  # random text can still be compared by kind and length
                o, g, n = (outline(z[k]["out"]) if k in z else None for z in (x, again, y))
                if o and o == g and n:
                    x[k], y[k] = {**x[k], "out": o}, {**y[k], "out": n}
                    shaky.discard(k)
                    by_shape.append(k)
            if by_shape:
                notes.append(f"{len(by_shape)} case(s) give a random result, so only its kind and length were compared")
            compare_cases(x, y, shaky, uses, F, a, notes, absent, hid)
            ran = len([k for k in x if k not in shaky])
            made = len([k for k in x if k not in shaky and x[k].get("likely", -1) >= 0])
            by = {}
            for k, d in x.items():
                by.setdefault(d.get("fn") or "", []).append(k not in shaky and not raised(d["out"]))
            good = sum(map(sum, by.values()))
            dull = [f for f, v in by.items() if f and f not in absent and not any(v)]
            if shaky:
                notes.append(f"{len(shaky)} case(s) change between runs of the old version (time or randomness) and were not compared, such as {min(shaky, key=len)[:100]}")
            blank = lambda m: re.sub(r"\d+", "N", m[1])
            known = {blank(m) for m in w0} | {blank([0, f["detail"]]) for f in F.items if f["level"] == "deprecated"}
            for m in w1:
                if blank(m) not in known:
                    known.add(blank(m))
                    F.add("deprecated", f"new {m[0]} while running the cases", m[1][:300])
    if dull:
        holes.append("only errors came back from the old version, so these were not really tested: " + ", ".join(dull[:lim(8)]) + (f" and {len(dull) - 8} more (--all)" if len(dull) > lim(8) else ""))
    if left and not a.cases:
        holes.append("not run: " + "; ".join(f"{n} at {at} ({why})" for n, at, why in left[:lim(6)]) + (f"; and {len(left) - 6} more (--all)" if len(left) > lim(6) else ""))

    tests = None
    if a.test and not dead and not types_only:
        c0, o0, l0 = benches[0].tests(a.test)
        tail = lambda o: "\n".join(o.splitlines()[-15:])
        if c0 != 0:
            gap = lost_module(o0, {a.package, *names}) if c0 is not None else None
            tests = f"could not run on the old version: '{gap}' is not here. Use --old installed, --fetch or --deps DIR" if gap else f"fail on the old version already ({'timed out' if c0 is None else f'exit {c0}'}), so they can't judge the upgrade"
            holes.append(f"tests {tests}\n{tail(o0)}")
        else:
            c1, o1, l1 = benches[1].tests(a.test)
            first = o1
            if c1 != 0 and c1 is not None:
                c1, o1, l1 = benches[1].tests(a.test)
            gap = lost_module(o1, {a.package, *names}) if c1 else None
            if gap:
                tests = f"could not run on the new version: '{gap}' is not here"
                holes.append(f"tests {tests}. Use --fetch or --deps DIR")
            elif c1 != 0:
                tests = f"pass on the old version, {'time out' if c1 is None else 'fail'} on the new"
                F.add("broken", f"the project's tests {tests}", tail(o1), [], "tests", 1)
            elif first is not o1:
                tests = "failed once and passed once on the new version"
                F.add("check", f"the project's tests {tests}", tail(first), [], "tests", 1)
            else:
                tests = "pass on both versions"
            idle = [w for w, o in (("old", o0), ("new", o1)) if ran_nothing(o)]
            if idle and c1 == 0:
                tests = f"could not check anything: the command ran no tests on the {' and '.join(idle)} version"
                holes.append(f"tests {tests}")
            if l0 != "yes" or l1 != "yes":
                seen = "loaded another copy of the package" if "other" in (l0, l1) else "were not seen loading the package"
                tests += f", but {seen}"
                holes.append(f"the tests {seen}, so a pass says nothing about this upgrade" + (" (before Node 22.15 ES module imports can't be seen)" if a.eco == "npm" and release(a.node) < (22, 15) else ""))
    if types_only:
        notes.append(f"{a.package} ships only types, so nothing was run. Run your type checker against the new version")
    proven = bool(types_only and api) or good > 0 or bool(tests and tests == "pass on both versions")

    src, log = changelog_text(a, old, new)
    for f in F.items:
        if f["level"] in ("broken", "changed", "deprecated") and log is not None:
            word = re.split(r"[\s:]", f["title"])[0].replace("()", "").rsplit(".", 1)[-1]
            if any(shown(n, a.eco).replace("()", "").endswith(word) for n in uses.names):
                named = [f"line {n}: {x.strip()[:160]}" for n, x in log if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", x)]
                part = src if a.changelog else f"the new part of {src}"
                f["changelog"] = [f"'{word}' does not appear in {part}"] if not named else [
                    f"{part} mentions '{word}', which may be about something else. Read it:", *("  " + x for x in named[:lim(3)]),
                    *([f"  and {len(named) - 3} more lines (--all shows them)"] if len(named) > lim(3) else [])]
    if log is None:
        notes.append("no changelog in the new version's files; get the release notes and pass --changelog FILE. Until then, call no difference intended")
    if uses.config:
        notes.append("settings are not compared; check by hand: " + places([w for w, _ in uses.config], lim(4)))
    if uses.commands:
        notes.append("commands are not run; check by hand: " + "; ".join(f"{w} {c[:60]}" for w, c in uses.commands[:lim(4)]) + (f"; and {len(uses.commands) - 4} more (--all)" if len(uses.commands) > lim(4) else ""))

    if a.unset:
        holes.append(f"the output names {', '.join(sorted(a.unset))}, which was left out, so differences may come from that. Pass a test value: --env {min(a.unset)}=test")
    bad = F.of("broken") + F.of("changed")
    called = any(u["calls"] for u in uses.names.values())
    blind = any(h.startswith(("the new version", "cases on", "tests fail", "tests could not")) for h in holes) or dim or (called or uses.commands and not uses.names) and not proven
    code = 2 if a.unset else 1 if bad else 2 if blind else 0
    verdict = {1: "PROBLEMS FOUND", 2: "COULD NOT FULLY CHECK", 0: "NO PROBLEM FOUND IN WHAT WAS RUN"}[code]
    data = {"verdict": verdict, "package": a.package, "old": old.label, "new": new.label, "cases": ran, "cases_added_by_script": made, "tests": tests, "findings": F.items, "footnotes": foot,
            "not_covered": holes, "notes": notes, "pins": uses.pins,
            "uses": {n: {"at": u["at"], "kinds": sorted(u["kinds"]), "calls": [c["shape"] for c in u["calls"]]} for n, u in uses.names.items()},
            "commands": uses.commands, "config": uses.config}

    out = [f"{a.package} {old.label} to {new.label}", ""]
    spots = {}
    for n, u in uses.names.items():
        spots.setdefault(shown(n, a.eco), []).extend(u["at"])
    out.append(f"USED IN {len(uses.files)} file(s), {len(spots)} name(s)")
    for n, at in sorted(spots.items(), key=lambda kv: -len(kv[1]))[:a.show]:
        out.append(f"  {n}  {places(at, lim(3))}")
    if len(spots) > a.show:
        out.append(f"  ... and {len(spots) - a.show} more (--all)")
    for w, line in uses.pins[:lim(5)]:
        out.append(f"  pinned: {w}  {line[:80]}")
    out.append("")
    for lv, title in (("broken", "BROKEN FOR THIS PROJECT"), ("changed", "DIFFERENT RESULTS"), ("expected", "ACCEPTED"), ("check", "CHECK THIS"), ("deprecated", "NEWLY DEPRECATED")):
        items = F.of(lv)
        if not items:
            continue
        seen = [f for f in items if not f["hidden"]]
        out.append(f"{title} ({len(items)})")
        for f in seen[:a.show]:
            out.append(f"  {f['title']}")
            out += [f"      {x}" for x in f["detail"].splitlines()]
            if f["at"]:
                out.append(f"      used at {places(f['at'], lim(4))}")
            if f.get("changelog"):
                out += [f"      {x}" for x in f["changelog"]]
        if len(seen) > a.show:
            hid.append(f"{len(seen) - a.show} item(s) under {title}")
        out.append("")
    if foot:
        out += ["FOOTNOTES"] + [f"  {x}" for x in foot[:a.show]] + [""]
        if len(foot) > a.show:
            hid.append(f"{len(foot) - a.show} footnote(s)")
    if holes:
        out += ["NOT COVERED"] + ["  " + x.replace("\n", "\n      ") for x in holes] + [""]
    if hid:
        out += ["HIDDEN (run again with --all to see it)"] + [f"  {x}" for x in hid] + [""]
    out += [f"! {x}" for x in notes]
    out.append(f"{verdict}: {len(F.of('broken'))} broken, {len(F.of('changed'))} different results, {len(F.of('check'))} to check, {len(F.of('deprecated'))} newly deprecated")
    out.append(f"cases compared: {ran}, {good} with a real result. Tests: {tests or ('not run' if a.test else 'not run (give --test)')}")
    if ran and a.cases:
        out.append(f"{ran - made} exact input(s) from your cases file, and {made} the script added for ANY, LANG, nearby values or other languages. Use exact() to run only yours." if made else "Only the inputs in your cases file were compared.")
    elif ran:
        out.append("Generated inputs include ones your users may never send. Trace each difference to a real input before calling it a bug.")
    return code, "\n".join(out), data


if __name__ == "__main__":
    try:
        main()
    except Exception:  # a crash must not look like "problem found"
        traceback.print_exc()
        fail("upgrade-check itself crashed, so nothing was checked. The lines above say where")
