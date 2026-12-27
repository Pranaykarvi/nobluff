#!/usr/bin/env python3
"""Run the same cases on two versions of the code and list every difference. Standard library only."""
import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

RUN = {".py": [sys.executable], ".js": ["node"], ".mjs": ["node"], ".ts": ["npx", "--no-install", "tsx"], ".sh": ["bash"], ".rb": ["ruby"]}
ERROR = re.compile(r"([A-Za-z_][\w.:]*)?(Error|Exception|Exit|Interrupt|Fault)(?=:|$)")
SETUP_ERROR = re.compile(r"\W*(ModuleNotFoundError|ImportError|LoadError|Error: Cannot find module|TranslationError)")
NUM = re.compile(r"\d[\d,_]*(?:\.\d+)?(?:[eE][-+]?\d+)?")
MINUS = re.compile(r"(?<!\w)-(?=[$€£]?\d)")
BIG = 10
CLEAR = 1.1
KINDS = ["value became an error", "number became 0", f"number changed {BIG}x or more", "sign changed", "value became empty", "true/false flipped",
         "different type or structure", "number changed", "different value", "error became a value", "different error type", "order changed",
         "digits only", "wording only", "error wording only"]
SERIOUS, MILD = KINDS.index("different value"), KINDS.index("digits only")
DATE = re.compile(r"\b\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?)?|\b\d\d?:\d\d(?::\d\d(?:\.\d+)?)?\b|\b\d\d?/\d\d?/\d{2,4}\b")
STRANGE = re.compile(r"""\b(?:None|null|undefined|nan|inf|infinity|True|False|negative|empty|huge|invalid)\b|\bb['"]|''|""|\[\]|\{\}|\(\)|(['"])\s*-?[\d.,]*\s*\1|[^\x20-\x7e]""", re.I)
GONE = object()


def fail(m):
    print(f"error: {m}", file=sys.stderr)
    sys.exit(2)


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


safe = None  # set in main
LEFTOVER = re.compile(r"UNIQUE constraint|[Dd]uplicate (key|entry)|[Aa]lready (exists|in use)|IntegrityError|EEXIST|EADDRINUSE")


def git(*args):
    r = subprocess.run(["git", *args], capture_output=True)
    if r.returncode:
        fail(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout.decode(errors="replace").strip()


class Crashed(Exception):
    pass


def leftover(text):
    """A hint when an error looks like data that an earlier run left behind."""
    return ("\nThis looks like data left by an earlier run, not a fault in this version: the project uses a database, file or service outside the copies. "
            "Point it at a fresh one, for example with --env, or create one in the cases script") if LEFTOVER.search(text) else ""


def execute(cmd, cwd, a, what, ref, merge=False):
    env = safe.env(cwd, PYTHONHASHSEED="0", NOBLUFF_REPO=os.getcwd(), NOBLUFF_REF=ref)
    code, out, err = safe.run(cmd, cwd, env, a.timeout, merge=merge)
    if code is None:
        fail(f"{what} timed out on {ref} after {a.timeout}s (raise --timeout)")
    if code == 127 and not isinstance(cmd, str):
        fail(f"cannot run {what}: {out}")
    return code, out.replace(str(cwd), "<copy>"), err


def prepare(ref, dst, a):
    gone = safe.copy(dst, a.files[ref]) if ref == "working" else safe.git_copy(ref, dst, a.files[ref])
    a.missing[ref] = [rel for rel in gone if not os.path.lexists(dst / rel)]
    if a.setup:
        code, out, _ = execute(a.setup, dst, a, "--setup", ref, merge=True)
        if code:
            fail(f"--setup failed on {ref} (exit {code})\n{out[-1500:]}{leftover(out)}")
    return dst


def run(driver, cwd, a, label):
    script = safe.target(cwd, f"_nobluff_cases{driver.suffix}")
    shutil.copy(driver, script)
    code, out, err = execute(RUN[driver.suffix] + [str(script)], cwd, a, "cases", label)
    a.texts += [out, err]
    if code:
        raise Crashed(f"exit {code}\n{err[-1500:]}")
    res = {}
    for n, line in enumerate(out.split("\n"), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            k = str(d["case"])
            v = {"error": str(d["error"])} if d.get("error") is not None and "out" not in d else d["out"]
        except (ValueError, KeyError, TypeError, AttributeError):
            fail(f"line {n} on {label} is not {{\"case\": ..., \"out\": ...}}: {line[:120]}")
        if k in res:
            fail(f"case name used twice: {k}")
        res[k] = v
    return res


def run_all(d, t, a):
    """Results of the old version, the old version again, and the new one."""
    # Copy names have equal length, so results that wrap or count characters of a path still match.
    old1, old2, new1 = (prepare(ref, t / name, a) for name, ref in (("old1", a.old), ("old2", a.old), ("new1", a.new)))
    outside = (f"\nThe same code ran without trouble a moment ago, so something outside the copies keeps its data: a database, a file or a service. "
               f"That says nothing about {a.old} or {a.new}. Point the cases at a fresh one, for example with --env")
    advice = ". Catch errors per case and record them. If a generated file is missing, create it with --setup"
    names = lambda: "".join(f"\nThe output names {n}, which was left out. Give a test value: --env {n}=test" for n in safe.missing(*a.texts))
    try:
        old = run(d, old1, a, a.old)
    except Crashed as e:
        fail(f"the cases crashed on {a.old}, before anything was compared{advice}\n{e}{leftover(str(e))}{names()}")
    try:
        again = run(d, old2, a, a.old)
    except Crashed as e:
        fail(f"the cases crashed on their second run\n{e}{outside}")
    try:
        return old, again, run(d, new1, a, a.new)
    except Crashed as e:
        try:
            run(d, prepare(a.old, t / "old3", a), a, a.old)
        except Crashed:
            fail(f"the cases crashed on {a.new}, and now on {a.old} too\n{e}{outside}")
        fail(f"the cases crashed on {a.new} but not on {a.old}{advice}\n{e}{leftover(str(e))}{names()}")


def key(v):
    return json.dumps(v, sort_keys=True, ensure_ascii=False)


def error_of(v):
    if isinstance(v, dict) and set(v) == {"error"} and v["error"]:
        return str(v["error"])
    return v if isinstance(v, str) and ERROR.match(v) else None


def plain(v):
    return "(missing)" if v is GONE else error_of(v) or (v if isinstance(v, str) else key(v))


def shape(v):
    if v is GONE:
        return "missing"
    e = error_of(v)
    if e:
        return re.split(r"[:\s]", e, maxsplit=1)[0]
    if v is None or isinstance(v, bool):
        return "null" if v is None else "bool"
    if isinstance(v, list):
        inner = sorted({shape(x) for x in v[:50]})
        return f"list of {'/'.join(inner[:3])}" if inner else "empty list"
    return {int: "int", float: "float", str: "text", dict: "object"}[type(v)]


def factor(x, y):
    if x == y:
        return 1
    lo, hi = sorted((abs(x), abs(y)))
    if lo == 0:
        return math.inf if hi >= 1 else 1
    try:
        return hi / lo if math.isfinite(x) and math.isfinite(y) else math.inf
    except OverflowError:  # integers too long for a float
        return math.inf if hi >= BIG * lo else 1


def decimals(v):
    return len(f"{v:.12f}".rstrip("0").partition(".")[2])


def number_change(x, y):
    if x == y:
        return "digits only", 1
    f = factor(x, y)
    if f < CLEAR or max(abs(x), abs(y)) < 1e15 and abs(x - y) <= 0.5000001 * 10 ** -min(decimals(x), decimals(y)):
        return "digits only", f  # small, or no more than rounding
    if y == 0:
        return "number became 0", f
    return f"number changed {BIG}x or more" if f >= BIG else "number changed", f


def strangeness(case):
    """0 for inputs people really send; higher for negative, fractional, huge, empty or mistyped ones."""
    s = re.sub(r"#\d+\s*$", "", case[len(function_of(case)):])
    score = 2 * len(STRANGE.findall(s))
    s = DATE.sub("", s)
    score += 2 * len(MINUS.findall(s))
    for t in NUM.findall(s):
        v = float(re.sub("[,_]", "", t))
        score += 2 if v >= 1e6 or "e" in t.lower() else v != int(v)
    return score


def text_change(x, y):
    if not x.strip() or not y.strip():
        return "value became empty" if x.strip() else "different value", 0
    nx, ny = NUM.findall(x), NUM.findall(y)
    if NUM.sub("N", MINUS.sub("", x)) == NUM.sub("N", MINUS.sub("", y)):
        if len(MINUS.findall(x)) != len(MINUS.findall(y)):
            return "sign changed", 0
        values = [[float(re.sub("[,_]", "", t)) for t in NUM.findall(DATE.sub("", v))] for v in (x, y)]
        return min((number_change(p, q) for p, q in zip(*values)), key=lambda c: (KINDS.index(c[0]), -c[1]), default=("digits only", 1))
    if nx == ny and ("".join(x.casefold().split()) == "".join(y.casefold().split()) or " " in x.strip() and " " in y.strip()):
        return "wording only", 0
    return "different value", 0


def differences(o, n, path=""):
    """Every changed part of a result, as (kind, size, path, old part, new part)."""
    eo, en = error_of(o), error_of(n)
    if eo or en:
        kind = ("value became an error" if not eo else "error became a value" if not en
                else "different error type" if shape(o) != shape(n) else "error wording only")
        return [(kind, 0, path, o, n)]
    number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if number(o) and number(n):
        if o * n < 0:
            return [("sign changed", 0, path, o, n)]
        return [(*number_change(o, n), path, o, n)]
    if type(o) is not type(n):
        return [("value became empty" if n is None else "different type or structure", 0, path, o, n)]
    if isinstance(o, bool):
        return [("true/false flipped", 0, path, o, n)]
    if isinstance(o, str):
        return [(*text_change(o, n), path, o, n)]
    if o and not n:
        return [("value became empty", 0, path, o, n)]
    if isinstance(o, list):
        if len(o) != len(n):
            return [("different type or structure", 0, path + "[]", o, n)]
        if sorted(map(key, o)) == sorted(map(key, n)):
            return [("order changed", 0, path, o, n)]
        found, pairs = [], [(path + "[]", x, y) for x, y in zip(o, n)]
    else:
        found = [("different type or structure", 0, f"{path}.{k}", o.get(k, GONE), n.get(k, GONE)) for k in sorted(o.keys() ^ n.keys())]
        pairs = [(f"{path}.{k}", o[k], n[k]) for k in o if k in n]
    return found + [d for p, x, y in pairs if key(x) != key(y) for d in differences(x, y, p)]


def worst(found):
    return min(found, key=lambda c: (KINDS.index(c[0]), -c[1]))


def compare(o, n):
    """The most suspicious change between two results."""
    return worst(differences(o, n))


class Expect(argparse.Action):
    """--expect starts a rule; --expect-change narrows the latest one."""
    def __call__(self, parser, ns, value, option=None):
        rules = ns.rules = list(ns.rules or [])
        try:
            if option == "--expect":
                if ns.loose:
                    parser.error("put --expect-change after the --expect it narrows")
                rules.append({"name": re.compile(value), "changes": [], "used": 0, "text": value})
                return
            if "=>" not in value:
                parser.error("--expect-change needs 'old-regex=>new-regex'")
            if not rules:
                ns.loose = True
                rules.append({"name": re.compile(""), "changes": [], "used": 0, "text": "any case"})
            old, new = (s.strip(" ") for s in value.split("=>", 1))
            re.compile(old)
            re.compile(re.sub(r"\\[1-9]", "x", new))
            rules[-1]["changes"].append({"old": re.compile(old), "new": new, "used": 0, "text": value})
        except re.error as e:
            parser.error(f"bad regex {value!r}: {e}")


def explained(x, y, changes):
    """Whether these changes, applied to the old text, give exactly the new text. Whatever they don't touch must be the same."""
    swaps = []
    for c in changes:
        for m in c["old"].finditer(x):
            filled = re.sub(r"\\([1-9])", lambda g: re.escape(m.group(int(g[1])) or "") if int(g[1]) <= m.re.groups else g[0], c["new"])
            swaps += [(m.span(), n.span(), c) for n in re.finditer(filled, y)]
    todo, seen = [(0, 0, ())], set()
    while todo:
        i, j, used = todo.pop()
        if used and x[i:] == y[j:]:
            for c in {id(c): c for c in used}.values():
                c["used"] += 1
            return True
        for (a, b), (p, q), c in swaps:
            if a >= i and p >= j and (b, q) != (i, j) and (b, q) not in seen and x[i:a] == y[j:p]:
                seen.add((b, q))
                todo.append((b, q, (*used, c)))
    return False


def unexplained(rules, k, o, n):
    """The parts of a difference that no rule accepts."""
    mine = [r for r in rules if r["name"].search(k)]
    bare = [r for r in mine if not r["changes"]]
    for r in bare:
        r["used"] += 1
    if bare:
        return []
    if GONE in (o, n):
        return [("different value", 0, "", o, n)]
    found, changes = differences(o, n), [c for r in mine for c in r["changes"]]
    if not changes or explained(plain(o), plain(n), changes):
        return found if not changes else []
    return [d for d in found if d[3] is GONE or d[4] is GONE or not explained(plain(d[3]), plain(d[4]), changes)]


def function_of(k):
    return re.split(r"[ =:#(]", k)[0] or k[:30]


def blank(s):
    return NUM.sub("N", s)[:80]


def view(o, n, width=220):
    at = next((i for i, (x, y) in enumerate(zip(o, n)) if x != y), min(len(o), len(n)))
    cut = max(0, at - 80)
    return [("..." if cut else "") + s[cut:cut + width].replace("\n", "\\n").replace("\r", "\\r") + ("..." if len(s) > cut + width else "") for s in (o, n)]


def group(parts):
    """parts is {case: its differences}. Cases go together when the same fields changed in the same way."""
    found = {}
    for k, ds in parts.items():
        kind, size, path, x, y = worst(ds)
        fields = tuple(sorted({d[2] for d in ds}))
        g = found.setdefault((function_of(k), kind, path, shape(x), shape(y), fields), {"cases": [], "patterns": {}})
        g["cases"].append((k, size))
        g["patterns"].setdefault((blank(plain(x)), blank(plain(y))), []).append(k)
    res = []
    for (fn, kind, path, so, sn, fields), g in found.items():
        top = max(s for _, s in g["cases"])
        odd = {k: strangeness(k) for k, _ in g["cases"]}
        example = min(g["cases"], key=lambda c: (odd[c[0]], -c[1], len(c[0])))[0]
        rare = min(g["patterns"].values(), key=len)
        res.append({"function": fn, "kind": kind, "at": path, "fields": list(fields), "old_shape": so, "new_shape": sn, "count": len(g["cases"]), "largest_factor": top if 1 < top < math.inf else None,
                    "example": example, "strangeness": odd[example], "patterns": len(g["patterns"]), "rarest": min(rare, key=lambda k: (odd[k], len(k))), "cases": [k for k, _ in g["cases"]]})
    # Within a tier, plain inputs come before strange ones; then the worse kind, then the rarer one.
    tier = lambda kind: (KINDS.index(kind) > SERIOUS) + (KINDS.index(kind) >= MILD)
    return sorted(res, key=lambda g: (tier(g["kind"]), g["strangeness"] > 0, KINDS.index(g["kind"]), g["count"], g["function"]))


def show(groups, limit, old, new):
    for g in groups[:limit]:
        k = g["example"]
        what = f"{g['old_shape']} -> {g['new_shape']}" + (f" at {g['at']}" if g["at"] else "")
        more = f", up to {g['largest_factor']:.3g}x" if (g["largest_factor"] or 0) >= 1.1 else ""
        if g["patterns"] > 1 and g["rarest"] != k:
            more += f"; {g['patterns']} patterns, rarest: {g['rarest'][:60]}"
        print(f"[{g['kind']}] {k[:120]}  ({what}{more})".replace("\n", "\\n") + (f"   [+{g['count'] - 1} similar]" if g["count"] > 1 else ""))
        o, n = view(plain(old[k]), plain(new[k]))
        print(f"   old: {o}\n   new: {n}")
        if len(differences(old[k], new[k])) > 1 and g["at"]:
            print("   changed: " + ", ".join(dict.fromkeys(f"{p} {plain(x)[:30]} -> {plain(y)[:30]}" for _, _, p, x, y in differences(old[k], new[k]) if p in g["fields"]))[:300])
    rest = {}
    for g in groups[limit:]:
        rest.setdefault(g["function"], Counter())[g["kind"]] += g["count"]
    if rest:
        print(f"\n... and {len(groups) - limit} more groups (use --show or --json):")
        for fn, c in list(rest.items())[:6]:
            text = ", ".join(f"{n} {kind}" for kind, n in c.most_common(4))
            print(f"   {fn[:60]}: {text}")
        if len(rest) > 6:
            print(f"   and {len(rest) - 6} more functions")


def ignored_files():
    r = subprocess.run(["git", "ls-files", "-o", "-i", "--exclude-standard"], capture_output=True, text=True, errors="replace")
    skip = Safety.SKIP | {"node_modules", ".venv", "venv"}
    return [f for f in r.stdout.splitlines() if not skip & set(Path(f).parts) and Path(f).suffix in {".py", ".so", ".mo", ".js", ".json", ".pyd", ".dylib", ".rb"}]


def same_errors(old, new, limit):
    """Reasons to believe the comparison did not reach the code, and functions that only ever raised."""
    total, reasons = len(old), []
    both = [error_of(v) for k, v in old.items() if k in new and error_of(v) and key(v) == key(new[k])]
    top = Counter(both).most_common(1)
    pct = 50 if limit is None else limit
    if top and top[0][1] * 100 > pct * total:
        reasons.append(f"{top[0][1]} of {total} cases gave this same error on both versions: {top[0][0][:200]}")
    elif len(both) == total and pct < 100:
        reasons.append(f"all {total} cases gave the same error on both versions")
    broken = [e for e in map(error_of, old.values()) if e and SETUP_ERROR.match(e)]
    if not reasons and len(broken) * 100 > (10 if limit is None else limit) * total:
        reasons.append(f"{len(broken)} of {total} cases could not load the code on the old version: {broken[0][:200]}")
    by_fn = {}
    for k, v in old.items():
        by_fn.setdefault(function_of(k), []).append(bool(error_of(v)) and k in new and key(v) == key(new[k]))
    return reasons, [f for f, v in by_fn.items() if len(v) >= 3 and all(v)]


FAILED = re.compile(r"\s*(?:FAILED\b|FAIL\b|FAIL:|ERROR\b:?|--- FAIL|not ok\b|[✕✖✗×]|\d+\) |rspec \./|\[ERROR\]).*\S")
CAUSE = re.compile(r"(?:E\s+)?(?:\w+\.)*\w*(?:Error|Exception|Exit|Failure)\b.*")


def failures(out, limit=12):
    """Each failed test by name, with the first error after it, then the last line."""
    names, at = {}, None
    for x in out.splitlines():
        if FAILED.match(x):
            at = names.setdefault(x.strip()[:200], [])
        elif at is not None and not at and CAUSE.match(x.strip()):
            at.append(x.strip()[:200])
    if not names:
        return tail(out)
    lines = [f"   {n}" + "".join(f"\n      {c}" for c in cause) for n, cause in list(names.items())[:limit]]
    return "\n".join(lines + [f"   and {len(names) - limit} more"] * (len(names) > limit)) + "\n" + tail(out, 1)


def put(src, dst):
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)


def old_tests(a, t):
    paths = [Path(p) for p in a.old_tests]

    def attempt(ref, name, tests=None):
        copy = prepare(ref, t / name, a)
        for p in paths:
            for link in a.missing[ref]:
                if Safety.under(str(p), link):
                    fail(f"--old-tests {p}: in {ref}, {link} is a link that points outside the project, so the old tests can't be put there safely")
            if tests:
                d = safe.target(copy, p)
                if d.is_dir():
                    shutil.rmtree(d)
                d.parent.mkdir(parents=True, exist_ok=True)
                put(tests / p, d)
            elif not (copy / p).exists():
                fail(f"--old-tests: {p} does not exist in {a.old}")
        return copy, lambda: execute(safe.rewrite(a.test_cmd, copy), copy, a, "--test-cmd", ref, merge=True)[:2]

    def blocked(out):
        names = safe.missing(out)
        if names:
            print(f"OLD TESTS: could not check. The failed run names {', '.join(names)}, which was left out. Give a test value: --env {names[0]}=test")
        return bool(names)

    first, go = attempt(a.old, "tst1")
    saved = t / "saved"  # before the run, which may change them
    for p in paths:
        (saved / p).parent.mkdir(parents=True, exist_ok=True)
        put(first / p, saved / p)
    code, out = go()
    if code:
        if not blocked(out):
            print(f"OLD TESTS: they fail on the old code itself (exit {code}), so the setup is wrong or some never passed. Fix or leave those out.\n" + failures(out) + leftover(out).lstrip())
        return "not checked"
    if re.search(r"\b(?:Ran 0 tests|no tests ran|collected 0 items)\b", out):
        print("OLD TESTS: the command ran no tests")
        return "not checked"
    code, out = attempt(a.new, "tst2", saved)[1]()
    if not code:
        print(f"OLD TESTS: pass on {a.old} and on {a.new}")
        return "passed"
    if blocked(out):
        return "not checked"
    if attempt(a.old, "tst3")[1]()[0]:
        print(f"OLD TESTS: could not check. They passed on {a.old}, failed on {a.new}, and now fail on {a.old} too. They are flaky, or something outside "
              "the copies keeps its data: a database, a file or a service. Point them at a fresh one, for example with --env\n" + failures(out))
        return "not checked"
    print(f"OLD TESTS: pass on {a.old}, FAIL on {a.new} (exit {code}). Each failure is a promise that changed.\n" + failures(out))
    return "failed"


def tail(out, n=12):
    return "\n".join("   " + x[:200] for x in out.rstrip().splitlines()[-n:]) + "\n"


def same_code(a):
    if a.new == "working":
        return subprocess.run(["git", "diff", "--quiet", a.old, "--", "."], capture_output=True).returncode == 0
    return git("rev-parse", f"{a.old}^{{tree}}") == git("rev-parse", f"{a.new}^{{tree}}")


def options():
    ap = argparse.ArgumentParser(description=__doc__, epilog="exit codes: 0 no unexpected differences, 1 differences or unstable cases, 2 could not check")
    ap.add_argument("cases", nargs="?", help="script that prints one JSON object per case; may be outside the repo")
    ap.add_argument("--old", required=True, help="git ref with the trusted behaviour")
    ap.add_argument("--new", default="working", help="git ref, or 'working' for the current files")
    ap.add_argument("--setup", metavar="CMD", help="shell command run in each temporary copy first, to create git-ignored build output. "
                    "$NOBLUFF_REPO is your repo, $NOBLUFF_REF the version. node_modules and venv are links to yours, so don't install into them")
    ap.add_argument("--expect", action=Expect, dest="rules", metavar="REGEX", help="case names whose change is intended")
    ap.add_argument("--expect-change", action=Expect, dest="rules", metavar="OLD=>NEW",
                    help="narrow the --expect before it to differences that this change explains completely; \\1 in NEW is what group 1 of OLD matched")
    ap.add_argument("--old-tests", action="append", default=[], metavar="PATH", help="also run the old version's copy of this test path against the new code")
    ap.add_argument("--test-cmd", metavar="CMD", help="command for --old-tests, such as 'python3 -m pytest -q tests'")
    ap.add_argument("--max-same-error", type=float, metavar="PCT", help="refuse to pass when more than this share of cases give one same error on both sides (default 50, or 10 for import errors)")
    ap.add_argument("--show", type=int, default=13, help="how many groups to print in full (default 13)")
    ap.add_argument("--json", metavar="FILE", help="write every difference to this file")
    ap.add_argument("--timeout", type=int, default=120, help="seconds for each run")
    Safety.options(ap)
    ap.set_defaults(loose=False, missing={}, texts=[], files={})
    a = ap.parse_args()
    a.rules = a.rules or []
    if not a.cases and not a.old_tests:
        ap.error("give a cases script, --old-tests, or both")
    if bool(a.old_tests) != bool(a.test_cmd):
        ap.error("--old-tests and --test-cmd go together")
    return a


def check_report_path(p):
    if not p.resolve().parent.is_dir():
        fail(f"no such folder for --json: {p}")
    if any(Safety.under(q, safe.root) for q in (os.path.realpath(p), os.path.abspath(p))):
        safe.state(p)
    if p.exists():
        try:
            mine = {"old", "new", "old_tests"} <= set(json.loads(p.read_text(encoding="utf-8")))
        except (ValueError, TypeError, OSError):
            mine = False
        if not mine:
            fail(f"--json would overwrite {p}, which isn't an earlier report")


def main():
    sys.stdout.reconfigure(errors="backslashreplace")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"  # git diff would otherwise refresh the user's index
    a = options()
    global safe
    safe = Safety(".", a, fail)
    a.old_tests = [safe.inside(p, "--old-tests", link_ok=True) for p in a.old_tests]
    if "." in a.old_tests:
        fail("--old-tests must be a path inside the project, not all of it")
    d = Path(a.cases) if a.cases else None
    if d and (not d.is_file() or d.suffix not in RUN):
        fail(f"cases must be a file ending in {', '.join(RUN)}")
    for ref in {a.old, a.new} - {"working"}:
        if ref.startswith("-"):
            fail(f"bad ref {ref}")
        if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{tree}}"], capture_output=True).returncode:
            fail(f"unknown version: {ref} (is this a git repo?)")
    if a.json:
        check_report_path(Path(a.json))
    a.files = {ref: safe.survey() if ref == "working" else safe.git_files(ref) for ref in {a.old, a.new}}
    safe.check_size([(a.files[a.old], 2 * bool(d) + 2 * bool(a.old_tests)), (a.files[a.new], bool(d) + bool(a.old_tests))])
    tests = None
    with safe.temp("behave-") as t:
        if d:
            old, again, new = run_all(d, t, a)
        if a.old_tests:
            tests = old_tests(a, t)
    if not d:
        if a.json:
            Safety.write(a.json, json.dumps({"old": a.old, "new": a.new, "old_tests": tests}, indent=1) + "\n")
        sys.exit({"passed": 0, "failed": 1}.get(tests, 2))
    if not old:
        fail("no cases were produced")

    shaky = sorted(k for k in old.keys() | again.keys() if key(old.get(k, "\0")) != key(again.get(k, "\0")))
    skip = set(shaky)
    diff = [k for k in old if k in new and k not in skip and key(old[k]) != key(new[k])]
    left = {k: unexplained(a.rules, k, old[k], new[k]) for k in diff}
    meant, bad = [k for k in diff if not left[k]], {k: ds for k, ds in left.items() if ds}
    only_old = [k for k in old if k not in new and k not in skip and unexplained(a.rules, k, old[k], GONE)]
    only_new = [k for k in new if k not in old and k not in skip and unexplained(a.rules, k, GONE, new[k])]
    groups, fine = group(bad), group({k: differences(old[k], new[k]) for k in meant})
    show(groups, max(0, a.show), old, new)

    distinct = len({key(v) for v in old.values()})
    print(f"\n{len(old)} cases, {distinct} distinct results: {len(bad)} unexpected differences, {len(meant)} intended, {len(shaky)} unstable")
    kinds = lambda gs: ", ".join(f"{n} {k}" for k, n in sorted(sum((Counter({g["kind"]: g["count"]}) for g in gs), Counter()).items(), key=lambda x: KINDS.index(x[0])))
    if bad:
        print("unexpected: " + kinds(groups))
    if meant:
        print("intended: " + kinds(fine) + ("   <- check that --expect is not hiding a regression" if any(KINDS.index(g["kind"]) < 6 for g in fine) else ""))
    for side, ks in ((a.old, only_old), (a.new, only_new)):
        if ks:
            print(f"{len(ks)} cases exist only on {side}, so were not compared: " + ", ".join(k[:50] for k in ks[:3]) + (" ..." if len(ks) > 3 else ""))
    for r in a.rules:
        if not r["used"] and not r["changes"]:
            print(f"--expect {r['text']!r} matched no difference")
        for c in r["changes"]:
            if not c["used"]:
                sample = next((plain(ds[0][3])[:60] for k, ds in bad.items() if r["name"].search(k)), None)
                print(f"--expect-change {c['text']!r} explained no difference" + (f". It is tried on each changed value, such as {sample!r}, and on the whole result" if sample else ""))
    if shaky:
        print("unstable cases change between runs of the OLD code; fix time or randomness: " + ", ".join(k[:60] for k in shaky[:5]))
        hint = leftover(" ".join(filter(None, (error_of(again.get(k)) for k in shaky))))
        if hint:
            print(hint.strip())
    if same_code(a):
        print("note: no tracked file differs between the two versions")
    if distinct < 5 or len(old) < 50:
        print("weak evidence: add more, and more varied, cases")
    broken, only_errors = same_errors(old, new, a.max_same_error)
    names = safe.missing(*a.texts)
    if names:
        broken.insert(0, f"the results name {', '.join(names)}, which was left out. Give a test value: --env {names[0]}=test")
    if only_errors and not broken:
        print("every case gave the same error on both sides, so nothing useful was compared for: " + ", ".join(only_errors[:5]) + (f" and {len(only_errors) - 5} more" if len(only_errors) > 5 else ""))
    if broken:
        print("\nWARNING: NOT A VALID COMPARISON\n" + "\n".join("   " + b for b in broken))
        print("   Fix the cases, or create missing build output with --setup. If this error is right, raise --max-same-error.")
        files = ignored_files()
        if files:
            print("   git-ignored files that a fresh copy lacks: " + ", ".join(files[:4]) + (f" and {len(files) - 4} more" if len(files) > 4 else ""))
    code = 2 if broken else 1 if bad or only_old or only_new or shaky or tests == "failed" else 2 if tests == "not checked" else 0
    if a.json:
        full = lambda gs: [{**g, "cases": [{"case": k, "old": old[k], "new": new[k]} for k in g["cases"]]} for g in gs]
        Safety.write(a.json, json.dumps({"old": a.old, "new": a.new, "exit": code, "cases": len(old), "distinct": distinct, "unexpected": full(groups), "intended": full(fine),
                                            "only_old": only_old, "only_new": only_new, "unstable": shaky, "invalid": broken, "only_errors": only_errors, "old_tests": tests}, indent=1) + "\n")
    sys.exit(code)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        fail(f"{type(e).__name__}: {e}")
