#!/usr/bin/env python3
"""Agree what 'done' means before the work, lock it, then check it. Standard library only.

Exit codes: 0 nothing wrong found, 1 problem found, 2 could not check.
"""
import argparse
import ast
import contextlib
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import warnings
from collections import Counter
from pathlib import Path

STATE = Path(".nobluff/done.json")
TESTS = re.compile(r"(^|/)(tests?|__tests__|spec|testdata|__snapshots__)/|(^|/)(test_[^/]*|tests|conftest)\.py$|_test\.(py|go|rb)$"
                   r"|[.-](test|spec|cy)\.[cm]?[jt]sx?$|_spec\.rb$|Tests?\.java$|\.snap$")
SNAPSHOT = re.compile(r"\.(snap|ambr|golden|approved\.\w+)$|(^|/)(__snapshots__|snapshots?|golden|expected)/")
PROSE = re.compile(r"\.(md|rst|png|jpe?g|gif|svg|pdf|ico)$", re.I)
LANG = {".py": "py", ".go": "go", ".java": "java", ".rb": "rb", **{x: "js" for x in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")}}
OTHER_CODE = {".kt", ".kts", ".rs", ".php", ".cs", ".swift", ".scala", ".c", ".cc", ".cpp", ".h", ".hpp", ".ex", ".exs", ".dart", ".sh", ".bats",
              ".groovy", ".clj", ".fs", ".vb", ".lua", ".pl", ".t", ".r", ".jl", ".hs", ".erl", ".m", ".mm", ".vue", ".svelte", ".feature"}
CACHE = re.compile(r"\.(pyc|pyo|class|o|so)$|(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.hypothesis|node_modules)/|(^|/)\.DS_Store$")
# Assertions that pin a value or an error, as opposed to "something came back".
EXACT = re.compile(r"(?i:equal|eql|raise|throw|almost|same)|[=!]=|[<>]=?(?!=*>)|\bnot in\b|\bin\b|\b(?:to )?(?:eq|be|match\w*|contain\w*|include)\b[ (]"
                   r"|\.(?:toBe|toMatch\w*|toHave\w*|toContain\w*|is|deep\w*)\(|\.expect\(|assert(?:In|Is|Dict|List|Count|Sequence|Greater|Less|Regex)\(|assert_(?:in|match|called\w*with)\b"
                   r"|\.(?:is|has|contains)[A-Z]\w*\(")
VAGUE = re.compile(r"\bis not None\b|[!=]==? ?(?:null|undefined|nil)\b|\.(?:is|be)?(?:NotNull|Truthy)\(")
SHARED = "(shared code)"


class CannotCheck(Exception):
    pass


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


# The contract -----------------------------------------------------------------

def seal(d):
    files = {}
    for f in d["files"]:
        p = Path(f)
        files[f] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    return hashlib.sha256(json.dumps([d["goal"], d["items"], files], sort_keys=True).encode()).hexdigest()


def git(*a, env=None, cwd=None, given=None):
    try:
        r = subprocess.run(["git", *a], capture_output=True, env=env, cwd=cwd, input=given)
    except FileNotFoundError:
        return 127, ""
    return r.returncode, r.stdout.decode("utf-8", "replace")


def commit(ref):
    code, sha = git("rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}")
    return None if code else sha.strip()


def default_base(tip="HEAD"):
    """Where this work began: the fork point from main on a branch, otherwise the tip itself."""
    here = commit(tip)
    if not here:
        return None, "no git commit found"
    name = git("rev-parse", "--abbrev-ref", tip)[1].strip()
    if name in ("main", "master"):
        return here, f"{tip}, since this is {name}"
    found = []
    for trunk in ("main", "master", "origin/main", "origin/master"):
        if commit(trunk):
            code, sha = git("merge-base", trunk, here)
            if not code:
                found.append((int(git("rev-list", "--count", f"{sha.strip()}..{here}")[1]), sha.strip(), f"merge base with {trunk}"))
    return min(found, key=lambda x: x[0])[1:] if found else (here, f"{tip}; no main or master to compare with")


def given_base(ref, tip="HEAD"):
    """A branch means 'where we left it'. Tags and commits are used as they are."""
    sha, here = commit(ref), commit(tip)
    if not sha:
        raise CannotCheck(f"unknown git ref {ref}")
    if git("rev-parse", "--symbolic-full-name", ref)[1].startswith(("refs/heads/", "refs/remotes/")) and here:
        code, fork = git("merge-base", sha, here)
        if not code and fork.strip() != sha:
            return fork.strip(), f"merge base with {ref}, which has moved on"
    return sha, ref


def why_nothing(base, why, tip="HEAD"):
    """Explain a base that is the code being checked, with a command that compares something."""
    here = commit(tip)
    text = "nothing to compare: the base is the same as the code being checked"
    if base != here:
        return text + ". Pick an earlier one with --base"
    name = git("rev-parse", "--abbrev-ref", tip)[1].strip()
    name = tip if name in ("", "HEAD") else name
    trunks = [t for t in ("main", "master", "origin/main", "origin/master") if commit(t)]
    holds = [t for t in trunks if t != name and git("merge-base", "--is-ancestor", here, t)[0] == 0]
    behind = [t for t in trunks if t != name and t not in holds and not git("merge-base", t, here)[0]]
    if holds and why != "from the contract":
        text = f"nothing to compare: {name} is already contained in {holds[-1] if name in trunks else next((h for h in holds if h in why), holds[0])}, so it adds nothing to it"
    if behind:
        text += f". Your {'local ' if '/' not in behind[0] else ''}{behind[0]} ({commit(behind[0])[:10]}) is different and older"
    pick = behind[0] if behind else commit(f"{here}~1") and f"{tip}~1"
    new = f" --new {tip}" if tip != "HEAD" else ""
    return text + (f". Try: guard --base {pick}{new}" + ("" if behind else ", or the commit before the work began") if pick else ". Pick an earlier one with --base")


# Reading test files -----------------------------------------------------------

def is_row(a):
    return a[0].startswith("row ")


class Case:
    def __init__(self, file, name, path=None):
        self.file, self.name, self.path = file, name, path or name
        self.asserts, self.skips, self.lines, self.body = [], [], [], ""

    def add(self, text, line, key=None):
        text = re.sub(r"\s+", " ", text).strip()
        squeezed = re.sub(r",([)\]}])", r"\1", re.sub(r"\s+", "", text)).replace("'", '"')
        self.asserts.append((key or squeezed, text, line))

    def count(self):
        """Assertions, leaving out table rows."""
        return sum(not is_row(a) for a in self.asserts)

    def keys(self):
        return Counter(a[0] for a in self.asserts)


def python_cases(file, src):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(src)
    src = src.replace("\r\n", "\n").replace("\f", " ")
    rows = src.split("\n")
    shared, cases = Case(file, SHARED), []
    called = lambda n: getattr(n.func, "attr", getattr(n.func, "id", "")) if isinstance(n, ast.Call) else ""
    is_assert = lambda n: re.match(r"(assert|fail$|raises$|warns$)", called(n))
    raw = [x.encode() for x in src.split("\n")]

    def text(n):
        part = raw[n.lineno - 1:n.end_lineno]
        part[-1] = part[-1][:n.end_col_offset]
        part[0] = part[0][n.col_offset:]
        return b"\n".join(part).decode("utf-8", "replace")

    def skips(nodes):
        for top in nodes:
            for n in ast.walk(top):
                word = getattr(n, "attr", getattr(n, "id", ""))
                if isinstance(n, (ast.Attribute, ast.Name)) and re.match(r"(skip|skipif|skipIf|skipUnless|skipTest|SkipTest|importorskip|xfail|expectedFailure)$", word):
                    yield re.sub(r"\s+", " ", rows[n.lineno - 1]).strip()

    def fill(case, top, stop=()):
        used, todo = set(), [top]
        while todo:
            n = todo.pop()
            if n in stop:
                continue
            kids = list(ast.iter_child_nodes(n))
            whole = None
            if isinstance(n, ast.Assert):
                case.add("assert " + text(n.test), n.lineno, ast.dump(n.test))
                whole, kids = n, []
            elif isinstance(n, (ast.With, ast.AsyncWith)) and any(is_assert(i.context_expr) for i in n.items):
                case.add(text(n), n.lineno, "with " + "".join(map(ast.dump, [i.context_expr for i in n.items] + n.body)))
                whole, kids = n, n.body
            elif is_assert(n):
                case.add(text(n), n.lineno, ast.dump(n))
                whole, kids = n, []
            elif isinstance(n, (ast.List, ast.Tuple)) and n.elts and all(isinstance(e, (ast.Tuple, ast.List, ast.Dict)) or called(e) == "param" for e in n.elts):
                for e in n.elts:
                    case.add(text(e), e.lineno, "row " + ast.dump(e))
                whole, kids = n, []
            elif called(n) == "parametrize" and len(n.args) > 1 and isinstance(n.args[1], (ast.List, ast.Tuple)):
                for e in n.args[1].elts:
                    case.add(text(e), e.lineno, "row " + ast.dump(e))
                whole, kids = n, []
            if whole is not None:
                used.update(range(whole.lineno, whole.end_lineno + 1))
            todo += reversed(kids)
        return used

    def visit(node, path, inherited, skip_here):
        for n in node.body:
            if isinstance(n, ast.ClassDef):
                other = [x for x in n.body if not (isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef)) and not re.match(r"(setUp|setup|asyncSetUp)", x.name))
                         and not isinstance(x, ast.ClassDef)]
                visit(n, path + [n.name], inherited + skip_here, list(skips(n.decorator_list + other)))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test"):
                case = Case(file, n.name, " > ".join(path + [n.name]))
                used = fill(case, n)
                case.skips = inherited + skip_here + list(skips([n]))
                first = min([n.lineno] + [d.lineno for d in n.decorator_list])
                kept = [rows[i - 1].strip() for i in range(first, n.end_lineno + 1) if i not in used]
                case.lines = [re.sub(rf"\bdef {n.name}\b", "def _", x) for x in kept if x and not x.startswith("#")]
                case.body = "\n".join(x.strip() for x in rows[n.lineno:n.end_lineno]) or rows[n.lineno - 1]
                cases.append(case)
                found.append(n)

    found = []
    top = [x for x in tree.body if not isinstance(x, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) or getattr(x, "name", "") == "setUpModule"]
    visit(tree, [], [], [t for t in skips(top) if not t.startswith(("import ", "from "))])
    fill(shared, tree, set(found))
    return cases, shared


STRING_OR_COMMENT = {"js": re.compile(r"[\"'`/]"), "go": re.compile(r"[\"'`/]"), "java": re.compile(r"[\"'/]"), "rb": re.compile(r"[\"'`/#]|^=begin\b", re.M)}


def string_end(s, i, lang):
    q, n = s[i], len(s)
    if lang == "java" and s.startswith('"""', i):
        end = s.find('"""', i + 3)
        return n if end < 0 else end + 3
    i += 1
    while i < n:
        c = s[i]
        if c == "\\" and not (q == "`" and lang == "go"):
            i += 2
        elif c == q:
            return i + 1
        elif c == "\n" and q != "`":
            return i
        elif q == "`" and lang == "js" and s.startswith("${", i):
            depth, i = 1, i + 2
            while i < n and depth:
                if s[i] in "\"'`":
                    i = string_end(s, i, lang)
                    continue
                depth += {"{": 1, "}": -1}.get(s[i], 0)
                i += 1
        else:
            i += 1
    return n


def blank(s, lang):
    """The source without comments, and again without string contents. Offsets stay the same."""
    clean, mask, i = list(s), list(s), 0

    def wipe(a, b, *targets):
        for t in targets:
            t[a:b] = ["\n" if c == "\n" else " " for c in s[a:b]]

    while True:
        m = STRING_OR_COMMENT[lang].search(s, i)
        if not m:
            return "".join(clean), "".join(mask)
        i = m.start()
        c, two = s[i], s[i:i + 2]
        if c == "=" or two == "/*" and lang != "rb":
            end = s.find("\n=end" if c == "=" else "*/", i + 2)
            end = len(s) if end < 0 else end + (5 if c == "=" else 2)
            wipe(i, end, clean, mask)
        elif c == "#" or two == "//" and lang != "rb":
            if c == "#" and i and not s[i - 1].isspace():
                i += 1
                continue
            end = s.find("\n", i)
            end = len(s) if end < 0 else end
            wipe(i, end, clean, mask)
        elif c == "/":
            before = s[max(0, i - 40):i].rstrip(" \t")
            r = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/\w*").match(s, i)
            if lang not in ("js", "rb") or not r or not re.search(r"(^|[(,=:\[!&|?{};~\n]|\b(return|match|if|unless|and|or))$", before):
                i += 1
                continue
            end = r.end()
            wipe(i + 1, end, mask)
        else:
            end = string_end(s, i, lang)
            wipe(i + 1, max(i + 1, end - 1), mask)
        i = max(end, i + 1)


def close(mask, i):
    """Offset just past the bracket that closes the one at i, or None."""
    depth = 0
    for m in re.compile(r"[()\[\]{}]").finditer(mask, i):
        depth += 1 if m[0] in "([{" else -1
        if not depth:
            return m.end()
    return None


def chain(mask, i):
    """Follow .name and (...) for as long as the expression goes on."""
    called = False
    while True:
        m = re.compile(r"\s*\??\.\s*[\w$]+|[ \t]*[(\[]").match(mask, i)
        if not m:
            return i if called else None
        if m[0][-1] in "([":
            end = close(mask, m.end() - 1)
            if not end:
                return None
            called, i = True, end
        else:
            i = m.end()


def elements(mask, i):
    """Spans of the comma separated parts of the bracket at i."""
    end = close(mask, i)
    if not end:
        return []
    out, start, depth = [], i + 1, 0
    for j in range(i + 1, end):
        c = mask[j]
        if c in "([{":
            depth += 1
        if c == "," and not depth or j == end - 1:
            if mask[start:j].strip():
                out.append((start, j))
            start = j + 1
        elif c in ")]}":
            depth -= 1
    return out


ASSERTS = {
    "js": r"(?<![\w$.])(?:[\w$]+\.)*?(?:assert\w*|expect\w*|should)(?![\w$])|\.(?:should|expect)\b"
          r"|\bt\.(?:is\w*|not\w*|equal\w*|deepEqual\w*|same\w*|strict\w*|throws\w*|rejects|true|false|truthy|falsy|like|regex|ok|match|snapshot)\b(?=\()",
    "java": r"(?<![\w.])(?:\w+\.)*?(?:assert\w+|expect\w*|verify\w*|fail)\b(?=\s*\()|\.andExpect\b",
    "go": r"\b(?:assert|require|is)\.[A-Z]\w*|\b(?:s|suite)\.(?:Require\(\)\.)?(?:Not)?(?:Equal|True|False|No|Nil|Error|Contains|Len|Empty|Panics|Greater|Less)\w*|\bExpect\b(?=\()"}
TABLES = {"js": r"\.each\s*\(\s*(?=\[)|\bof\s*(?=\[\s*[\[{])|=\s*(?=\[\s*[\[{])", "java": r"@(?:Csv|Value)Source\s*\((?:\s*\w+\s*=)?\s*(?=\{)|@(?:Csv|Value)Source\s*(?=\()",
          "go": r"(?:\[\]|map\[\w+\])(?:struct\s*(?=\{)|\*?[\w.]+\s*(?=\{\s*[{\"]))"}
SKIPS = {"js": r"\b(?:it|test|describe|context|suite)(?:\.\w+)*\.(?:skip|todo|failing|fixme)\w*\b|(?<![\w.])x(?:it|test|describe|context)\s*\(|\bthis\.skip\(|\bt\.(?:skip|todo)\(|\bskip:\s*(?!false)",
         "go": r"\b\w+\.Skip\w*\(", "java": r"@(?:Disabled|Ignore)\w*|\bAssumptions?\.\w+\(|\bassum(?:e|ing)\w+\(|enabled\s*=\s*false",
         "rb": r"^\s*(?:skip|pending)\b.*|\bx(?:it|describe|context|specify)\b|\bskip:\s*(?!false)"}
GO_FAIL = r"\b(?:t|tb|b|f|s\.T\(\))\.(?:Error|Fatal|Fail)\w*(?=\()"
ONLY = re.compile(r"\b(?:it|test|describe|context|suite)(?:\.\w+)*\.only\b|(?<![\w.])f(?:it|describe)\s*\(")


def find_spans(src, clean, mask, lang):
    """Test cases as (start, end, name, name start, path)."""
    cases, groups = [], []
    if lang == "js":
        head = re.compile(r"(?<![\w$.])(?:(?:t|QUnit|Deno)\.)?([xf]?(?:it|test|specify)|[xf]?(?:describe|context)|suite)((?:\.\w+)*)\s*(?=[(`])")
        for m in head.finditer(mask):
            i = m.end()
            if m[2].endswith((".each", ".for", ".skipIf", ".runIf")):
                i = close(mask, i) if mask[i] == "(" else string_end(src, i, lang)
                i = i and re.compile(r"\s*").match(mask, i).end()
            if not i or i >= len(mask) or mask[i] != "(":
                continue
            args = elements(mask, i)
            if len(args) < 2:
                continue
            a, b = args[0]
            name = clean[a:b].strip()
            a += len(clean[a:b]) - len(clean[a:b].lstrip())
            if name[0] in "\"'`":
                name = name[1:-1]
            elif not re.fullmatch(r"[\w$.]+", name):
                continue
            entry = (m.start(), close(mask, i), name, a)
            (groups if re.search("describe|context|suite", m[1]) else cases).append(entry)
    elif lang == "go":
        for m in re.finditer(r"^func\s+(?:\([^)\n]*\)\s*)?((?:Test|Fuzz)\w*)\s*\([^)]*\)\s*(?=\{)", mask, re.M):
            cases.append((m.start(), close(mask, m.end()) or len(mask), m[1], m.start(1)))
    elif lang == "java":
        for m in re.finditer(r"@(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate)\b|\bpublic\s+void\s+(?=test\w*\s*\()", mask):
            i = m.start()
            while True:
                a = re.compile(r"\s*@[\w.]+[ \t]*").match(mask, i)
                if not a:
                    break
                i = a.end()
                if mask[i:i + 1] == "(":
                    i = close(mask, i) or len(mask)
            sig = re.compile(r"[^;{}()=]*?\b(\w+)\s*\([^{};]*?\)[^{};()]*(?=\{)").match(mask, i)
            if sig and not any(c[0] <= sig.start(1) < c[1] for c in cases):
                start = m.start()
                while True:  # annotations written above @Test belong to it too
                    up = re.search(r"@[\w.]+(?:\([^()]*\))?\s*$", mask[max(0, start - 2000):start])
                    if not up:
                        break
                    start -= len(up[0])
                cases.append((start, close(mask, sig.end()) or len(mask), sig[1], sig.start(1)))
    else:
        head = re.compile(r"^([ \t]*)(?:(x?(?:it|test|specify|scenario)|x?(?:describe|context|feature)|RSpec\.describe)\b[ (]+(?=[\"'A-Z:])(.*?)\)?\s*\bdo\b[^\n]*|def\s+(test_\w+[?!]?).*|class\s+(\w+).*)$", re.M)
        for m in head.finditer(mask):
            stop = re.compile(rf"^{m[1]}end\b", re.M).search(mask, m.end())
            end = stop.end() if stop else len(mask)
            at = next(g for g in (3, 4, 5) if m[g] is not None)
            name = clean[m.start(at):m.end(at)].strip().strip("\"'")
            group = m[5] or re.search("describe|context|feature", m[2] or "")
            (groups if group else cases).append((m.start(), end, name, m.start(at)))
    cases = [c for c in cases if c[1] and not any(o is not c and o[0] <= c[0] and c[1] <= (o[1] or 0) and (o[0], o[1]) != (c[0], c[1]) for o in cases)]
    return [(*c, [g for g in groups if g[1] and g[0] <= c[0] and c[1] <= g[1]]) for c in cases]


def find_asserts(clean, mask, lang):
    """Spans of assertions and table rows, and which of them are rows."""
    out, rows = [], set()
    if lang == "rb":
        at = 0
        for m in re.finditer(r"^([ \t]*)(?:.*?[\s{(;])?(?:assert\w*|refute\w*|expect|is_expected|flunk|\S+\.(?:should|must|wont)\w*)\b[^\n]*", mask, re.M):
            if m.start() < at:
                continue
            start = re.compile(r"assert|refute|expect|is_expected|flunk|\S+\.(?:should|must|wont)").search(mask, m.start()).start()
            end = m.end()
            if re.search(r"\bdo(\s*\|[^|]*\|)?\s*$", mask[start:end]):
                stop = re.compile(rf"^{m[1]}end\b[^\n]*", re.M).search(mask, end)
                end = stop.end() if stop else end
            while end < len(mask):
                part = mask[start:end]
                more = sum(part.count(c) for c in "([{") > sum(part.count(c) for c in ")]}") or re.search(r"[,.\\]\s*$", part) or re.match(r"\s*\.\w", mask[end:end + 200])
                if not more:
                    break
                stop = mask.find("\n", end + 1)
                end = len(mask) if stop < 0 else stop
            out.append((start, end))
            at = end
        return out, rows
    for m in re.finditer(TABLES[lang], mask):
        i = m.end()
        if lang == "go" and "struct" in m[0]:
            i = close(mask, i)
            i = i and re.compile(r"\s*").match(mask, i).end()
            if not i or mask[i:i + 1] != "{":
                continue
        rows.update(elements(mask, i))
    out += rows
    if lang == "java":
        out += [m.span() for m in re.finditer(r"\bassert\s+[^;]+;|@Test\s*\([^()]*expected\s*=[^()]*\)", mask)]
    if lang == "go":
        ifs = []
        for m in re.finditer(r"\bif\b", mask):
            depth = 0
            for j in range(m.end(), len(mask)):
                depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(mask[j], 0)
                if mask[j] == "{" and not depth:
                    ifs.append((m.start(), j, close(mask, j) or j))
                    break
        for m in re.finditer(GO_FAIL, mask):
            around = [x for x in ifs if x[1] < m.start() < x[2]]
            out.append(max(around)[:2] if around else (m.start(), close(mask, m.end()) or m.end()))
    at = 0
    for m in re.finditer(ASSERTS[lang], mask):
        if m.start() >= at:
            end = chain(mask, m.end())
            if end:
                at = end
                out.append((m.start(), end))
    out, kept = sorted(set(out), key=lambda x: (x[0], -x[1])), []
    for a in out:
        if not kept or a[0] >= kept[-1][1]:
            kept.append(a)
    return kept, rows


def bracket_cases(file, src, lang):
    clean, mask = blank(src, lang)
    spans = find_spans(src, clean, mask, lang)
    asserts, rows = find_asserts(clean, mask, lang)
    skips = [m for m in re.finditer(SKIPS[lang], mask, re.M)]
    line = lambda i: src.count("\n", 0, i) + 1
    row_key = lambda x, y: "row " + re.sub(r"\s+", "", clean[x:y]).replace("'", '"') if (x, y) in rows else None
    shared, cases, taken = Case(file, SHARED), [], set()
    first = min((s[0] for s in spans), default=0)
    for a, b, name, name_at, groups in spans:
        case = Case(file, name, " > ".join([g[2] for g in groups] + [name]))
        body = list(clean[a:b])
        at = name_at - a
        body[at:at + len(name) + 2] = " " * len(body[at:at + len(name) + 2])
        case.body = "\n".join(x.strip() for x in "".join(body).splitlines() if x.strip())
        for x, y in asserts:
            if a <= x < b:
                taken.add((x, y))
                case.add(clean[x:y], line(x), row_key(x, y))
                body[x - a:y - a] = " " * len(body[x - a:y - a])
        if lang == "go":  # wording of a failure message is not part of the check
            for m in re.finditer(GO_FAIL, mask[a:b]):
                end = (close(mask, a + m.end()) or b) - a
                body[m.start():end] = " " * (end - m.start())
        case.lines = [re.sub(r"\s+", " ", x).strip() for x in "".join(body).splitlines() if re.search(r"\w", x)]
        heads = [(g[0], g[3]) for g in groups]
        for m in skips:
            if a <= m.start() < b or any(x <= m.start() < y for x, y in heads) or lang == "java" and m[0][0] == "@" and m.start() < first:
                case.skips.append(re.sub(r"\s+", " ", clean[m.start():m.end()]).strip(" ("))
        cases.append(case)
    for x, y in asserts:
        if (x, y) not in taken:
            shared.add(clean[x:y], line(x), row_key(x, y))
    shared.only = len(ONLY.findall(mask)) if lang == "js" else 0
    return cases, shared


# Comparing --------------------------------------------------------------------

LITERAL = re.compile(r"\"(?:\\.|[^\"\\])*\"|\b\d[\w.]*")
exact = lambda t: bool(EXACT.search(t)) and not VAGUE.search(t)
alike = lambda a, b: difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def pair_up(old, new):
    """Match old test cases to new ones: same place, then moved, then renamed."""
    pairs, left = {}, list(new)

    def take(o, options, best=lambda n: 0):
        if options:
            n = max(options, key=lambda n: (n.keys() == o.keys(), n.file == o.file, best(n)))
            pairs[o] = n
            left.remove(n)

    covers = lambda n, o: not o.keys() - n.keys()
    for o in old:
        take(o, [n for n in left if n.file == o.file and n.path == o.path])
    for o in old:
        if o not in pairs:
            take(o, [n for n in left if n.name == o.name and (n.file == o.file or n.path == o.path)])
    for o in old:
        if o not in pairs:
            take(o, [n for n in left if n.body == o.body])
    for o in old:
        if o not in pairs and o.asserts:
            take(o, [n for n in left if covers(n, o) and alike(o.body, n.body) >= (0.3 if n.name == o.name else 0.5)], lambda n: alike(o.body, n.body))
    return pairs, left


def changes(o, n, spare):
    """Assertions that went, each with its closest replacement if there is one; then rows removed and rows added."""
    lost, came = o.keys() - n.keys(), n.keys() - o.keys()
    gone, fresh = [], []
    for a in o.asserts:
        if lost[a[0]] > 0:
            lost[a[0]] -= 1
            if spare[a[0]] > 0:
                spare[a[0]] -= 1
            else:
                gone.append(a)
    for a in n.asserts:
        if came[a[0]] > 0:
            came[a[0]] -= 1
            fresh.append(a)
    rows_gone, rows_new = [a for a in gone if is_row(a)], [a for a in fresh if is_row(a)]
    gone, fresh = [a for a in gone if not is_row(a)], [a for a in fresh if not is_row(a)]
    out, free = {}, list(fresh)
    for score, i, a in sorted(((alike(g[1], f[1]), -i, f) for i, g in enumerate(gone) for f in fresh), key=lambda x: (-x[0], -x[1])):
        if score >= 0.3 and -i not in out and a in free:
            out[-i] = a
            free.remove(a)
    for i in range(len(gone)):
        if i not in out and free:
            out[i] = free.pop(0)
    return [(g, out.get(i)) for i, g in enumerate(gone)], rows_gone, rows_new


def edited_lines(o, n):
    """Other lines that differ, and those of them where only a value changed."""
    same = lambda x: x.replace("'", '"').rstrip(";,")
    a, b = Counter(map(same, o.lines)), Counter(map(same, n.lines))
    gone, came = list((a - b).elements()), list((b - a).elements())
    values = []
    for g in gone:
        shape = LITERAL.sub("0", g)
        twin = next((c for c in came if LITERAL.sub("0", c) == shape), None) if shape != g else None
        if twin:
            came.remove(twin)
            values.append((g, twin))
    return bool(gone or came), values


class Report:
    def __init__(self):
        self.warn, self.notes, self.blind = [], [], []
        self.edited, self.compared, self.base_tests = [], 0, 0


def short(t):
    return t if len(t) < 300 else t[:297] + "..."


def guard(base, new=None, why=""):
    """Look for tests that were made easier rather than code that was made right."""
    r = Report()
    code, names = git("ls-tree", "-r", "-z", "--name-only", base)
    if code:
        raise CannotCheck(f"cannot read {base[:12]}")
    known = {f for f in names.split("\0") if f}
    r.base_tests = sum(bool(TESTS.search(f)) for f in known)
    code, names = git("diff", "--no-ext-diff", "--no-renames", "--relative", "--name-only", "-z", base, *([new] if new else []), "--")
    if code:
        raise CannotCheck("git diff failed")
    touched = {f for f in names.split("\0") if f and not CACHE.search(f)}
    if not new:
        touched |= {f for f in git("ls-files", "-o", "-z", "--exclude-standard")[1].split("\0") if f and not f.startswith(".nobluff/") and not CACHE.search(f)}
    if not touched:
        raise CannotCheck(why_nothing(base, why, new or "HEAD"))
    if not r.base_tests:
        raise CannotCheck("no test files at the base, so there was nothing to compare")

    def at(ref, f):
        if ref:
            code, text = git("show", f"{ref}:./{f}")
            return None if code else text
        return Path(f).read_bytes().decode("utf-8", "replace") if Path(f).is_file() else None

    olds, news, shared_old, shared_new, removed_files, new_text = [], [], {}, {}, {}, {}
    for f in sorted(x for x in touched if TESTS.search(x) and not PROSE.search(x)):
        old, now = at(base, f) if f in known else None, at(new, f)
        new_text[f] = now
        if old is not None:
            r.edited.append(f)
        if old is None and now is None:
            continue
        lang = LANG.get(Path(f).suffix.lower())
        if not lang:
            if old is None:
                continue
            if SNAPSHOT.search(f):
                r.compared += 1
                if now is None:
                    removed_files[f] = old
                elif Counter(old.splitlines()) - Counter(now.splitlines()):
                    r.warn.append(f"CHECK THIS  {f}: saved expected output changed")
            elif Path(f).suffix.lower() in OTHER_CODE:
                r.blind.append(f"{f}: this language is not supported")
            else:
                r.notes.append(f"{f}: test data {'removed' if now is None else 'edited'}")
            continue
        try:
            a = b = None
            if old is not None:
                a = python_cases(f, old) if lang == "py" else bracket_cases(f, old, lang)
            if now is not None:
                b = python_cases(f, now) if lang == "py" else bracket_cases(f, now, lang)
        except (SyntaxError, ValueError, RecursionError) as e:
            if old is not None:
                r.blind.append(f"{f}: could not be parsed ({e})")
            continue
        if a:
            olds += a[0]
            shared_old[f] = a[1]
            if a[0] or a[1].asserts:
                r.compared += 1
            elif old.strip() and now is not None:
                r.notes.append(f"{f}: edited, but no tests or assertions were recognised in it")
            if now is None:
                removed_files[f] = old
        if b:
            news += b[0]
            shared_new[f] = b[1]
        if b and getattr(b[1], "only", 0) > (getattr(a[1], "only", 0) if a else 0):
            if a:
                r.warn.append(f"LIKELY WEAKER  {f}: new .only marker, so other tests no longer run")
            else:
                r.notes.append(f"{f}: new file uses .only; some runners then skip every other test")

    pairs, extra = pair_up(olds, news)
    spare = {}
    for n in extra:
        spare.setdefault(n.file, Counter()).update(n.keys())
    lost = {}
    for o in olds:
        if o not in pairs:
            lost.setdefault(o.file, []).append(o)
    for f in dict.fromkeys([*lost, *removed_files]):
        gone = lost.get(f, [])
        names = ", ".join(o.name for o in gone)
        count = sum(o.count() for o in gone)
        if f in removed_files:
            if gone:
                r.warn.append(f"LIKELY WEAKER  {f}: file removed, losing {names} ({count} assertions)")
            elif SNAPSHOT.search(f) and removed_files[f] not in new_text.values():
                r.warn.append(f"CHECK THIS  {f}: saved expected output removed")
        else:
            total = lambda cs: sum(c.count() for c in cs if c.file == f)
            r.warn.append(f"LIKELY WEAKER  {f}: tests removed or renamed: {names}; assertions went from {total([*olds, shared_old[f]])} to {total([*news, shared_new[f]])}")

    def compare(o, n, spare, where):
        found, rows_gone, rows_new = changes(o, n, spare)
        if not found and not rows_gone:
            return False
        went, came = [g[1] for g, _ in found], [c[1] for _, c in found if c]
        x, y = sum(map(exact, went)), sum(map(exact, came))
        why = []
        if len(came) < len(went):
            why.append(f"{len(went) - len(came)} assertion(s) removed")
        if y < x:
            why.append(f"fewer exact assertions ({x} to {y} among those changed)")
        weaker = bool(why) or len(rows_gone) > len(rows_new)
        if found and not why:
            why.append("assertion changed")
        if rows_gone:
            why.append(f"{len(rows_gone)} test row(s) removed, {len(rows_new)} added")
        text = f"{'LIKELY WEAKER' if weaker else 'CHECK THIS'}  {where}: {'; '.join(why)}"
        for g, c in found:
            text += f"\n    - {short(g[1])}  (was line {g[2]})\n    + " + (f"{short(c[1])}  (line {c[2]})" if c else "nothing in its place")
        if rows_gone:
            text += "".join(f"\n    - row {short(g[1])}  (was line {g[2]})" for g in rows_gone) + "".join(f"\n    + row {short(c[1])}  (line {c[2]})" for c in rows_new)
        r.warn.append(text)
        return True

    skipped, moved = {}, Counter()
    for o, n in pairs.items():
        where = f"{n.file}: {n.path}"
        told = compare(o, n, spare.get(n.file, Counter()), where)
        if len(n.skips) > len(o.skips):
            fresh = list((Counter(n.skips) - Counter(o.skips)).elements())
            skipped.setdefault((n.file, fresh[0]), []).append(n.name)
            told = True
        differs, values = edited_lines(o, n)
        if values:
            r.warn.append(f"CHECK THIS  {where}: a value used by this test changed" + "".join(f"\n    - {short(a)}\n    + {short(b)}" for a, b in values))
        elif differs and not told:
            r.notes.append(f"{where}: edited, same assertions")
        if o.name != n.name and not told:
            r.notes.append(f"{o.file}: {o.name} is now {n.file}: {n.name}, same assertions")
        elif o.file != n.file and not told:
            moved[o.file, n.file] += 1
    r.notes += [f"{a}: {count} test(s) moved to {b}, same assertions" for (a, b), count in moved.items()]
    for (f, mark), who in skipped.items():
        r.warn.append(f"LIKELY WEAKER  {f}: new skip or expected failure ({short(mark)}) on {', '.join(who)}")

    pool = Counter()
    for f, n in shared_new.items():
        pool.update(n.keys() - shared_old[f].keys() if f in shared_old else n.keys())
    for c in extra:
        pool.update(c.keys())
    for f, o in shared_old.items():
        compare(o, shared_new.get(f) or Case(f, SHARED), pool, f"{f}: {SHARED}")
    return r


# Old tests on new code --------------------------------------------------------

def repo_top():
    return Path(git("rev-parse", "--show-toplevel")[1].rstrip("\n")).resolve()


FAILED = re.compile(r"^\s*(?:FAILED\b|FAIL\b|FAIL:|ERROR:? |--- FAIL|not ok\b|[✕✖✗×]|\d+\) |rspec \./|\[ERROR\]).*", re.M)
def first_failure(out):
    """The first lines that say what failed, then the last line."""
    lines = [x for x in out.splitlines() if x.strip()]
    at = next((i for i, x in enumerate(lines) if FAILED.match(x) or re.match(r"E\s|\s*(\w+\.)*\w*(Error|Exception)\b", x)), 0)
    return lines[at:at + 4] + (lines[-1:] if len(lines) > at + 4 else [])


NO_TESTS = re.compile(r"^Ran 0 tests|collected 0 items|no tests ran|^(?:#|ℹ) tests 0$|No tests found", re.M)


def run_old(cmd, base, new, edited, a):
    """Run the edited test files as they were at the base against the new code. True, False, or CannotCheck."""
    if not edited:
        print("\nold tests: no existing test file was edited, so there is nothing to put back")
        return True
    top = repo_top()
    safe, here = Safety(top, a, fail), Path.cwd().resolve().relative_to(top)
    files = safe.git_files(new) if new else safe.survey()
    safe.check_size([(files, 2)])
    with safe.temp() as tmp:
        def attempt(name, put_back):
            copy = tmp / name
            if new:
                safe.git_copy(new, copy, files)
            else:
                safe.copy(copy, files)
            for f in put_back:
                old = subprocess.run(["git", "show", f"{base}:./{f}"], capture_output=True)
                if old.returncode:
                    raise CannotCheck(f"cannot read {f} at {base[:10]}")
                to = safe.target(copy, here / f)
                to.parent.mkdir(parents=True, exist_ok=True)
                to.write_bytes(old.stdout)
            safe.target(copy, here / "x").parent.mkdir(parents=True, exist_ok=True)
            code, out, _ = safe.run(safe.rewrite(cmd, copy), copy / here, safe.env(copy, copy / here), a.timeout)
            names = safe.missing(out)
            if code != 0 and names:
                raise CannotCheck(f"the tests name {', '.join(names)}, which was left out. Give a test value: --env {names[0]}=test")
            return code, out.strip() if code is not None else f"timed out after {a.timeout}s"

        code, out = attempt("old", edited)
        tail = "\n".join("    " + x for x in out.splitlines()[-8:])
        if code is None or code in (126, 127) or NO_TESTS.search(out):
            raise CannotCheck(f"the old tests did not run: {cmd}\n{tail}")
        print(f"\nold tests on the new code, put back from {base[:10]}: {', '.join(edited)}")
        if not code:
            print("  they pass")
            return True
        lines = list(dict.fromkeys(m[0].strip() for m in FAILED.finditer(out)))
        now, now_out = attempt("now", [])
        if now:
            already = {m[0].strip() for m in FAILED.finditer(now_out)}
            lines = [x for x in lines if x not in already]
            if not lines:
                raise CannotCheck(f"the command fails with today's tests too, so the old ones show nothing: {cmd}\n{tail}")
        print(f"  FAILED (exit {code})")
        print("\n".join("    " + short(x) for x in lines) or tail)
        print("  Each one is either a regression or a deliberate change. Find out which.")
        return False


def show(r, base, why, new):
    print(f"tests at {base[:10]} ({why}) compared with {new or 'the working folder'}")
    for w in r.warn:
        print(w)
    for b in r.blind:
        print(f"NOT CHECKED  {b}")
    if r.notes:
        print("Read these too:")
        for n in r.notes:
            print(f"  {n}")
    if not r.warn and not r.blind:
        print("no weakened tests found: " + (f"{len(r.edited)} existing test file(s) edited. Read them; this check is easy to get past." if r.edited
                                             else "no existing test file was edited"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start", help="begin a contract")
    p.add_argument("goal")
    p.add_argument("--base", help="commit to compare tests with (default: merge base with main or master on a branch, otherwise HEAD)")
    p.add_argument("--force", action="store_true", help="replace an existing contract")
    p = sub.add_parser("add", help="add a requirement")
    p.add_argument("requirement")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", help="command that exits 0 only when this is true")
    g.add_argument("--manual", help="what a person must look at")
    p.add_argument("--files", nargs="*", default=[], help="check files to lock with the contract")
    p.add_argument("--keep", action="store_true", help="something that already works and must stay working")
    p = sub.add_parser("lock", help="fix the contract and run every check once")
    p.add_argument("--timeout", type=int, default=300, help="seconds for each check")
    p.add_argument("--late", action="store_true", help="the work already exists, so passing now is fine")
    Safety.options(p, copies=False)
    p = sub.add_parser("run", help="run the checks and look for weakened tests")
    p.add_argument("--timeout", type=int, default=300, help="seconds for each check")
    Safety.options(p, copies=False)
    p = sub.add_parser("guard", help="look for weakened tests only")
    p.add_argument("--base", help="older side (default: the contract's base, or as for start)")
    p.add_argument("--new", metavar="REF", help="newer side, without checking it out (default: the working folder)")
    p.add_argument("--run-old", metavar="CMD", help="also run this test command on a copy with the edited test files put back as they were")
    p.add_argument("--timeout", type=int, default=600, help="seconds for --run-old")
    Safety.options(p)
    a = ap.parse_args()
    Safety.refs(a, fail)
    safe = Safety(".", a if a.cmd in ("lock", "run") else None, fail)
    safe.state(STATE)
    with safe.locked(STATE) if a.cmd in ("start", "add") else contextlib.nullcontext():
        command(a, safe)


def command(a, safe):

    if a.cmd == "start":
        if STATE.exists() and not a.force:
            fail("a contract exists; use --force to replace it")
        base, why = given_base(a.base) if a.base else default_base()
        Safety.write(STATE, json.dumps({"goal": a.goal, "base": base, "items": [], "files": [], "seals": []}, indent=1))
        return print("contract started\n" + (f"tests will be compared with {base[:10]} ({why}); use --base to change it" if base else f"tests will not be compared: {why}"))
    try:
        d = json.loads(STATE.read_text()) if STATE.exists() else None
    except ValueError:
        fail(f"{STATE} is damaged")
    if a.cmd == "guard":
        if a.new and not commit(a.new):
            fail(f"unknown git ref {a.new}")
        tip = a.new or "HEAD"
        if a.base:
            base, why = given_base(a.base, tip)
        elif d and d.get("base"):
            base, why = d["base"], "from the contract"
        else:
            base, why = default_base(tip)
        if not base:
            fail(why)
        r = guard(base, a.new, why)
        show(r, base, why, a.new)
        passed = True
        if a.run_old:
            sys.stdout.flush()
            try:
                passed = run_old(a.run_old, base, a.new, r.edited, a)
            except CannotCheck as e:
                print(f"error: {e}", file=sys.stderr)
                passed = None
        sys.exit(1 if r.warn or passed is False else 2 if r.blind or passed is None else 0)
    if not d:
        fail("no contract; run start")
    if a.cmd == "add":
        if d["seals"]:
            print("note: contract was already locked; lock it again and tell the user what changed")
        missing = [f for f in a.files if not Path(f).is_file()]
        if missing:
            fail(f"no such file: {', '.join(missing)}")
        a.files = [safe.inside(f, "a check file") for f in a.files]
        d["items"].append({"text": a.requirement, "check": a.check, "manual": a.manual, "keep": a.keep})
        d["files"] = sorted(set(d["files"]) | set(a.files))
        Safety.write(STATE, json.dumps(d, indent=1))
        return print(f"{len(d['items'])}. {a.requirement}")
    if not d["items"]:
        fail("the contract is empty")
    env = safe.env(".")

    def check(cmd):
        """Exit code, output and whether it failed for lack of a variable that was left out."""
        code, out, _ = safe.run(cmd, os.getcwd(), env, a.timeout)
        names = safe.missing(out) if code else []
        if names:
            out += f"\nit names {', '.join(names)}, which was left out. Give a test value: --env {names[0]}=test"
        return code, out.strip() if code is not None else f"timed out after {a.timeout}s", bool(names) or code in (126, 127)

    if a.cmd == "lock":
        for i, it in enumerate(d["items"], 1):
            if not it["check"]:
                print(f"{i}. manual          {it['text']}")
                continue
            code, out, unable = check(it["check"])
            ok = code == 0
            if unable:
                print(f"{i}. CAN'T RUN (exit {code})  {it['text']}")
            elif it["keep"]:
                print(f"{i}. {'ok, must stay' if ok else 'ALREADY BROKEN'}  {it['text']}")
            elif a.late:
                print(f"{i}. {'met' if ok else 'NOT MET'}  {it['text']}")
            else:
                print(f"{i}. {'SUSPICIOUS: passes before any work' if ok else 'fails, as it should'}  {it['text']}")
            if it["keep"] and not ok:
                print("     This was meant to work already, but it fails before any new change is judged. Either it was broken earlier, the"
                      "\n     check is wrong, or, with --late, the finished work broke it. Try the check on the base commit to tell which.")
            if not ok and out:
                print("\n".join("     " + x[:160] for x in first_failure(out)))
        with safe.locked(STATE):
            if json.loads(STATE.read_text()) != d:
                fail("the contract changed while its checks were running; lock it again")
            d["seals"].append(seal(d))
            Safety.write(STATE, json.dumps(d, indent=1))
        return print(f"locked {d['seals'][-1][:12]}" + (f" (lock #{len(d['seals'])})" if len(d["seals"]) > 1 else ""))

    if not d["seals"]:
        fail("lock the contract first")
    if seal(d) != d["seals"][-1]:
        print("PROBLEM: the contract or its check files changed after locking; restore them, or lock again and tell the user why")
        sys.exit(1)
    print(d["goal"])
    bad = people = broken = 0
    for i, it in enumerate(d["items"], 1):
        if not it["check"]:
            people += 1
            print(f"{i}. LOOK  {it['text']}  ({it['manual']})")
            continue
        code, out, unable = check(it["check"])
        ok = code == 0
        bad += not ok
        broken += unable
        print(f"{i}. {'PASS' if ok else 'CANNOT RUN' if unable else 'FAIL'}  {it['text']}")
        if not ok and out:
            print("\n".join("      " + x for x in out.splitlines()[-6:]))
    warn = []
    print()
    try:
        if not d["base"]:
            raise CannotCheck("this contract has no git base")
        r = guard(d["base"], None, "from the contract")
        show(r, d["base"], "from the contract", None)
        warn = r.warn
        tests = f"{len(warn)} test warnings" + (f", {len(r.blind)} test files not checked" if r.blind else "")
    except CannotCheck as e:
        print(f"NOT CHECKED  weakened tests: {e}")
        tests = "tests not compared"
    auto = len(d["items"]) - people
    print(f"\n{'NOT DONE' if bad else 'CHECKS PASS' if auto else 'NOTHING CHECKED'}: {auto - bad}/{auto} checks, {people} for a person to look at, {tests}")
    sys.exit(1 if warn or bad > broken else 2 if broken or not auto else 0)


if __name__ == "__main__":
    try:
        main()
    except CannotCheck as e:
        fail(e)
    except Exception as e:
        fail(f"{type(e).__name__}: {e}")
