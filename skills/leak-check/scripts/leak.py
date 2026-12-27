#!/usr/bin/env python3
"""Check the claim "we don't log or expose private data" on your own project, on this machine.

  leak.py template             print a scenario to fill in
  leak.py run scenario.py      push marked fake values through the app, then search all it produced
  leak.py static [folder]      read the code for risky logging and debug settings (approximate)
  leak.py forms TEXT --value V  try the search: is this made-up value in this text, in any form?

Every run makes new fake values, starts the app in a temporary copy, and gives it local fake
services to call. .env files are not copied and secret-looking shell variables are not passed on.
Exit 0: nothing found. 1: something found. 2: could not check, which is never a pass.
Standard library only.
"""
import base64
import binascii
import bisect
import gzip
import hashlib
import html
import http.client
import importlib.util
import io
import ipaddress
import json
import random
import socket
import socketserver
import sqlite3
import traceback
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, quote_plus, unquote, urlencode, urlsplit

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

LINKED = {"node_modules", ".venv", "venv"}
SKIPPED = {".git", ".hg", "__pycache__", ".pytest_cache", ".mypy_cache", ".tox", ".nobluff"}
BUILD = {"dist", "build", "out", ".next", ".nuxt", ".output", "public", "static", "assets"}
SOURCE = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".rb", ".go", ".php", ".java", ".kt", ".cs", ".vue", ".svelte"}
ENV_SAMPLE = re.compile(r"\.(example|sample|template|dist)$")
MAX_FILE = 50 * 1024 * 1024
MAX_HITS = 200


class Stop(Exception):
    """The check could not be done."""


# ---------------------------------------------------------------- fake values

def squash(s):
    return re.sub(r"[\W_]+", "", s).lower()


def luhn(digits):
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (1 + i % 2)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


# Published test numbers that payment providers accept in test mode. They belong to nobody.
TEST_CARDS = {"4242424242424242", "4000000000000002", "4000000000009995", "4111111111111111", "5555555555554444",
              "378282246310005", "6011111111111117"}


class Value:
    """One fake value, what counts as a telling piece of it, and how much a mask may show."""

    def __init__(self, name, text, cores=None, piece=8, first=0, last=0, hashed=None):
        self.name, self.text = name, text
        self.cores = [squash(c) for c in (cores or [text])]
        self.piece, self.first, self.last = piece, first, last
        self.is_email = re.fullmatch(r"\S+@[\w.-]+", text) is not None
        self.full = squash(text)
        self.short = len(self.full) < 8
        self.digits = self.full.isdigit()
        self.hashes = {}
        for h in ("md5", "sha1", "sha256", "sha512") if hashed else ():
            for t in {text, text.lower(), self.full}:
                d = hashlib.new(h, t.encode()).digest()
                self.hashes[d.hex()] = h
                self.hashes[base64.b64encode(d).decode()] = h
        self.hash_level = hashed
        self.b64 = set()
        raw = text.encode()
        for shift in range(3):
            n = len(raw) - (len(raw) + shift) % 3
            enc = base64.b64encode(b"\0" * shift + raw[:n]).decode()
            enc = enc[[0, 2, 3][shift]:].rstrip("=")
            self.b64 |= {enc, enc.replace("+", "-").replace("/", "_")}
        self.every = [(c, sorted({c[i:i + piece] for i in range(len(c) - piece + 1)})) for c in self.cores if len(c) >= piece]
        self.windows = self.every


def email_value(name, text):
    local = text.split("@")[0]
    return Value(name, text, [local], hashed="check", first=2, last=1)


def unshare(values):
    """A piece that sits in two values, such as a mail domain or a token's header, points at neither."""
    for v in values:
        others = [o.full for o in values if o.full != v.full]
        v.windows = [(c, [w for w in all_ if not any(w in o for o in others)]) for c, all_ in v.every]
    return values


def tracked_value(name, text):
    """A secret the app made during the run: a session token, a reset link, a one-time code."""
    if not isinstance(text, str) or not text.strip():
        raise Stop(f"t.track({name!r}): expected some text, got {type(text).__name__}. The app may not have made the secret")
    text = text.strip()
    if "://" in text or text.startswith("/"):
        parts = re.findall(r"[A-Za-z0-9_.-]+", unquote(text.split("://")[-1].partition("/")[2]))
        text = max(parts, key=len, default="")
    if len(squash(text)) < 6:
        raise Stop(f"t.track({name!r}): fewer than 6 letters and digits, too short to search for safely")
    jwt = re.fullmatch(r"[\w-]{8,}\.[\w-]{8,}\.[\w-]{16,}", text)
    guessable = text.isdigit() and len(text) <= 10
    return Value(name, text, [text.rsplit(".", 1)[1]] if jwt else None, piece=12, first=8, last=4, hashed="leak" if guessable else None)


def make_values(over):
    r = random.SystemRandom()
    letters, mixed = "bdfgklmnprstvz", "abcdefghjkmnpqrstuvwxyz23456789"
    word = lambda n: "".join(r.choice(letters) + r.choice("aeiou") for _ in range(n))
    rand = lambda n: "".join(r.choice(mixed) for _ in range(n))
    first, last = "Zq" + word(3), "Quix" + word(4)
    local = f"zq{rand(4)}.{rand(4)}+{rand(4)}-{rand(4)}"   # a mask that forgets dots, + or - shows here
    while True:
        card = "99" + "".join(r.choice("0123456789") for _ in range(14))
        if not luhn(card) and len(set(card)) > 5:
            break
    street = f"{r.randint(2000, 9999)} Zq{word(4)} Row"
    text = {
        "name": f"{first} {last}", "email": f"{local}@example.com",
        "phone": f"+1{r.choice('2345678')}{r.randint(2, 9)}{r.randint(2, 9)}55501{r.randint(10, 99)}",
        "address": f"{street}, Flat 9", "card": card,
        "password": f'Zq7&"%{rand(7)}{r.choice("ABCDEFGHJK")}{rand(6)}',
        "token": f"nbfake_{rand(32)}", "id_number": f"9{r.randint(10, 99)}-00-{r.randint(1000, 9999)}",
        "control": f"nbcontrol{rand(14)}",
    }
    bad = [k for k in over if not isinstance(over[k], str)]
    if bad:
        raise Stop(f"VALUES must be text: {', '.join(bad)}")
    if "control" in over:
        raise Stop("VALUES can't replace the control value")
    for k, v in over.items():
        d = re.sub(r"\D", "", v)
        if 13 <= len(d) <= 19 and len(squash(v)) == len(d) and luhn(d) and d not in TEST_CARDS:
            raise Stop(f"VALUES: {k} passes the card checksum, so it could be somebody's card. Use a published test number.")
        if any(p.search(v) for _, p, _ in SHAPES):
            raise Stop(f"VALUES: {k} looks like a real secret. Use a made-up value.")
        if len(squash(v)) < 8 or len(set(squash(v))) < 4 and d not in TEST_CARDS:
            raise Stop(f"VALUES: {k} is too short or too plain to search for. Use 8 or more letters and digits that appear nowhere else.")
    text.update(over)
    nm = [w for w in text["name"].split() if len(squash(w)) >= 8] or [text["name"]]
    made = {
        "name": Value("name", text["name"], nm, hashed="check", first=2, last=2),
        "email": email_value("email", text["email"]),
        "phone": Value("phone", text["phone"], [re.sub(r"^\+1", "", text["phone"])], hashed="leak", first=4, last=4),
        "address": Value("address", text["address"], [text["address"].split(",")[0]], first=4, last=4, piece=10),
        "card": Value("card", text["card"], first=6, last=4, hashed="leak"),
        "password": Value("password", text["password"], hashed="leak"),
        "token": Value("token", text["token"], [re.sub(r"^nbfake_", "", text["token"])], first=11, last=4, piece=10),
        "id_number": Value("id_number", text["id_number"], hashed="leak", last=4, piece=7),
        "control": Value("control", text["control"], [text["control"][9:]], piece=12),
    }
    for k in over:
        if k not in made:
            made[k] = email_value(k, text[k]) if re.fullmatch(r"\S+@[\w.-]+", text[k]) else Value(k, text[k], first=2, last=4)
    unshare(list(made.values()))
    return made


# ---------------------------------------------------------------- finding values in text

ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|u\{([0-9a-fA-F]{1,6})\}|x([0-9a-fA-F]{2})|(.))", re.S)
MASK = re.compile(r"(?:[*\u2022\u25cf\u2588#]{2,}|[xX]{3,}|\u2026|\.{3})(?:[ \-]*(?:[*\u2022\u25cf\u2588#]{2,}|[xX]{3,}))*")
BLOB = re.compile(r"[A-Za-z0-9+/_-]{12,}={0,2}")
HEXES = re.compile(r"(?:[0-9a-fA-F]{2}){8,}|(?:[0-9a-fA-F]{2}[ :]){7,}[0-9a-fA-F]{2}")
WRAPPED = re.compile(r"(?<=[A-Za-z0-9+/_-]{40})=?\r?\n(?=[A-Za-z0-9+/=_-])")
DIGITS = re.compile(r"\d(?:[ ().\-+/_]{0,2}\d)+")


def unescape(s):
    def one(m):
        code = m.group(1) or m.group(2) or m.group(3)
        if code:
            n = int(code, 16)
            return chr(n) if n < 0x110000 else ""
        return {"n": "\n", "t": "\t", "r": "\r"}.get(m.group(4), m.group(4))
    return ESCAPE.sub(one, s)


def unbase64(s):
    out = []
    for m in BLOB.finditer(s):
        b = m.group().rstrip("=").replace("-", "+").replace("_", "/")
        b = b[:len(b) - (len(b) % 4 == 1)]
        with contextlib.suppress(binascii.Error, ValueError):
            out.append(base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-8", "replace"))
    return "\n".join(out)


def unhex(s):
    return "\n".join(bytes.fromhex(re.sub("[ :]", "", m.group())).decode("utf-8", "replace") for m in HEXES.finditer(s))


def views(text, label=(), depth=0):
    """The text as it is, and after undoing each encoding, up to three deep."""
    yield label, text
    if depth == 3:
        return
    tries = []
    if "%" in text:
        tries.append(("URL-encoded", unquote(text)))
    if "\\" in text:
        tries.append(("JSON-escaped", unescape(text)))
    if "&" in text:
        tries.append(("HTML-escaped", html.unescape(text)))
    whole = WRAPPED.sub("", text)
    if whole != text:
        tries.append(("wrapped over lines", whole))
    if "base64" not in label or depth < 2:
        tries.append(("base64", unbase64(text)))
        tries.append(("hex", unhex(text)))
    for how, new in tries:
        if new and new != text:
            yield from views(new, label + (how,), depth + 1)


def longest(core, text, piece):
    """Length of the longest run of core that appears in text."""
    best = 0
    for i in range(len(core)):
        n = max(best + 1, piece)
        while i + n <= len(core) and core[i:i + n] in text:
            best, n = n, n + 1
    return best


def match(text, values):
    """{value name: (form, level)} for one piece of text. Never returns the text itself."""
    found = {}
    seen = list(views(text))

    def say(label, x=""):
        how = [b for b in label if b != "JSON-escaped"]      # escaping hides nothing from a reader
        return ", ".join([" then ".join(how)] * bool(how) + [x] * bool(x)) or "readable"

    for label, view in seen:                          # exact, before anything looser
        low = view.lower()
        for v in values:
            if v.name in found:
                continue
            if v.short:
                if re.search(rf"(?<![A-Za-z0-9]){re.escape(v.text)}(?![A-Za-z0-9])", view):
                    found[v.name] = (say(label), "leak")
            elif v.text in view:
                found[v.name] = (say(label), "leak")
            elif v.text.lower() in low:
                found[v.name] = (say(label, "upper or lower case changed"), "leak")
            elif any(b in view for b in v.b64):
                found[v.name] = (say(label, "base64"), "leak")
    whole = {v.name: v.full for v in values}
    for a in [a for a in found if any(a != b and whole[a] != whole[b] and whole[a] in whole[b] for b in found)]:
        del found[a]                                  # part of a longer value found in the same text
        values = [v for v in values if v.name != a]
    for label, view in seen:
        left = [v for v in values if v.name not in found]
        if not left:
            break
        low, flat = view.lower(), squash(view)
        runs = "\n".join(squash(m.group()) for m in DIGITS.finditer(view))
        masks = [(view[max(0, m.start() - 30):m.start()], view[m.end():m.end() + 30]) for m in MASK.finditer(view)][:5000]
        for v in left:
            form = loose(v, view, low, runs if v.digits else flat, masks)
            if form:
                found[v.name] = (say(label, form[0]), form[1])
    return found


def loose(v, view, low, pool, masks):
    if v.full in pool and not v.short:
        return "formatting changed", "leak"
    for core, windows in v.windows:
        if any(w in pool for w in windows):
            n = longest(core, pool, v.piece)
            return "one part in full" if n == len(core) else f"cut to a piece of {n} characters out of {len(v.full)}", "leak"
    for d, h in v.hashes.items():
        if d in (low if d.isalnum() and len(d) in (32, 40, 64, 128) else view):
            return f"plain {h}, no salt, easy to guess", v.hash_level
    for a, b in masks:
        a, b = squash(a), squash(b.split("@")[0] if v.is_email else b)
        for whole in {v.cores[0]} if v.is_email or v.name == "address" else {v.full, v.cores[0]}:
            k = next((n for n in range(min(len(a), len(whole)), 0, -1) if a.endswith(whole[:n])), 0)
            j = next((n for n in range(min(len(b), len(whole)), 0, -1) if b.startswith(whole[-n:])), 0)
            if 4 <= k + j < len(whole) and (k > v.first or j > v.last):
                return f"masked, but shows {k + j} of {len(whole)} characters", "leak"
    return None


def search(text, values, base=1):
    """[(line, value name, form, level)]. Splits in half until each hit is on one line."""
    hits = []
    lines = text.split("\n")

    def look(a, b, want):
        if len(hits) >= MAX_HITS:
            return
        got = match("\n".join(lines[a:b]), [v for v in values if v.name in want])
        if not got:
            return
        if b - a == 1:
            hits.extend((base + a, k, form, level) for k, (form, level) in got.items())
            return
        mid, before = (a + b) // 2, len(hits)
        look(a, mid, set(got))
        look(mid, b, set(got))
        seen = {h[1] for h in hits[before:]}
        hits.extend((base + a, k, form, level) for k, (form, level) in got.items() if k not in seen and len(hits) < MAX_HITS)

    names = {v.name for v in values}
    for i in range(0, len(lines), 400):
        look(i, min(i + 402, len(lines)), names)
    return sorted(set(hits))


def self_test(values):
    """The search must find the control in every form it claims to handle."""
    c = values["control"]
    e = json.dumps({"k": c.text})
    forms = [c.text, c.text.upper(), "-".join(c.text[i:i + 4] for i in range(0, len(c.text), 4)), c.text[9:21], c.text.encode().hex(),
             base64.b64encode(("ab" + e).encode()).decode(), "".join(f"%{ord(x):02X}" for x in c.text), "".join(f"\\u{ord(x):04x}" for x in c.text),
             quote(quote_plus(base64.b64encode(e.encode()).decode()))]
    for f in forms:
        if not any(h[1] == "control" for h in search("x\n" * 5 + "at=" + f + "\nx", [c])):
            raise Stop("the search failed its own test")
    if search("nothing here " * 50, list(values.values())):
        raise Stop("the search found a value in plain text that has none")


# Real-looking secrets. Only the type and place are ever printed.
SHAPES = [
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "leak"),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----(?:\\[rn]|\s)*[A-Za-z0-9+/]{40}"), "leak"),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{60,})"), "leak"),
    ("Stripe live key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{20,}"), "leak"),
    ("Slack token", re.compile(r"\bxox[abprs]-\d{8,}-[\w-]{10,}"), "leak"),
    ("Slack webhook", re.compile(r"hooks\.slack\.com/services/T\w{6,}/B\w{6,}/\w{16,}"), "leak"),
    ("SendGrid key", re.compile(r"\bSG\.[\w-]{16,}\.[\w-]{30,}"), "leak"),
    ("AI provider key", re.compile(r"\bsk-(?:proj-|ant-)[\w-]{32,}|\bsk-[A-Za-z0-9]{40,}"), "leak"),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"), "leak"),
    ("database address with a password", re.compile(
        r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)(?:\+\w+)?://[^\s:/@\"'`{}$<>]*:[^\s@/\"'`{}$<>]{6,}@"
        r"(?!localhost|127\.|0\.0\.0\.0|example|host\b|db\b|\w+[:/])[\w.-]+\.\w+"), "leak"),
    ("Google API key, may be meant to be public", re.compile(r"\bAIza[\w-]{35}"), "check"),
]


def real_secrets(text):
    """[(line, type, level)]"""
    out = []
    for name, rx, level in SHAPES:
        for m in rx.finditer(text):
            s = m.group()
            if re.search(r"example|placeholder|changeme|your[_-]|xxxx|0000000|1234567890", s, re.I) or len(set(s[-20:])) < 7:
                continue
            out.append((text.count("\n", 0, m.start()) + 1, name, level))
    return sorted(set(out))


def hide(text):
    for _, rx, _ in SHAPES:
        text = rx.sub("[hidden]", text)
    return text


# ---------------------------------------------------------------- reading files

def decode(b):
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return b.decode("utf-16", "replace")
    if len(b) > 20 and b[:4000].count(0) > len(b[:4000]) * 0.35:
        for enc, odd in (("utf-16-le", 1), ("utf-16-be", 0)):
            if b[odd:4000:2].count(0) > len(b[:4000]) * 0.35:
                return b.decode(enc, "replace")
    return b.decode("utf-8", "replace")


def unpack(name, b, notes, depth=0):
    """[(inner name, text)]: opens gzip, zip (so xlsx and docx too) and simple PDF streams."""
    if depth < 3 and b[:2] == b"\x1f\x8b":
        try:
            data = zlib.decompressobj(31).decompress(b, MAX_FILE)
            return unpack(name, data, notes, depth + 1)
        except zlib.error:
            notes.append(f"{name}: damaged gzip, not searched inside")
    if depth < 3 and b[:4] == b"PK\x03\x04":
        out, left = [], MAX_FILE
        try:
            with zipfile.ZipFile(io.BytesIO(b)) as z:
                for i in z.infolist():
                    if i.is_dir():
                        continue
                    if i.flag_bits & 1 or i.file_size > left:
                        notes.append(f"{name}: {'locked' if i.flag_bits & 1 else 'very large'} archive, not fully searched")
                        break
                    left -= i.file_size
                    out += unpack(f"{name}!{i.filename}", z.read(i), notes, depth + 1)
            return out
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, OSError):
            notes.append(f"{name}: damaged archive, not searched inside")
    if b[:5] == b"%PDF-":
        parts = [b]
        for m in re.finditer(rb"stream\r?\n(.*?)endstream", b, re.S):
            with contextlib.suppress(zlib.error):
                parts.append(zlib.decompressobj().decompress(m.group(1), MAX_FILE))
        notes.append(f"{name}: PDF text can be stored in ways this can't read. Look at it")
        return [(name, "\n".join(decode(p) for p in parts))]
    return [(name, decode(b))]


def read_sqlite(path, notes):
    """[(table.column, [cell text])]"""
    out = []
    with tempfile.TemporaryDirectory(prefix="leakdb") as d:
        for end in ("", "-wal", "-journal"):
            if os.path.exists(str(path) + end):
                shutil.copyfile(str(path) + end, os.path.join(d, "x.db" + end))
        con = sqlite3.connect(os.path.join(d, "x.db"))
        try:
            con.text_factory = lambda b: b.decode("utf-8", "replace")
            q = lambda s: '"' + s.replace('"', '""') + '"'
            for (table,) in con.execute("select name from sqlite_master where type='table'").fetchall():
                try:
                    cur = con.execute(f"select * from {q(table)} limit 100001")
                    rows = cur.fetchall()
                except sqlite3.Error:
                    notes.append(f"table {table} in {path.name} could not be read")
                    continue
                if len(rows) > 100000:
                    notes.append(f"table {table} in {path.name}: only the first 100000 rows searched")
                for i, col in enumerate(cur.description or ()):
                    cells = [x[i] for x in rows]
                    out.append((f"{table}.{col[0]}", ["" if c is None else (decode(c) if isinstance(c, bytes) else str(c)) for c in cells]))
        finally:
            con.close()
    return out


# ---------------------------------------------------------------- pointing at the code

STRING = re.compile(r'"((?:\\.|[^"\\\n])*)"|\'((?:\\.|[^\'\\\n])*)\'|`((?:\\.|[^`\\])*)`', re.S)
HOLES = re.compile(r"\$\{[^}]*\}|#\{[^}]*\}|\{[^{}]*\}|%[-#0-9.]*(?:\(\w+\))?[a-zA-Z]|\\[nrt]")
FRAME = re.compile(r'File "([^"]+)", line (\d+)|([^\s()"\']+\.(?:[cm]?[jt]sx?|rb|go|php)):(\d+)')
ACCESS = re.compile(r"\"?(?:GET|POST|PUT|PATCH|DELETE|HEAD) (?:\S+\?\S+|\S+(?: HTTP/\d|\"?.{0,20}\b[1-5]\d\d\b))")
WRITES = re.compile(r"log|print|console|write|raise|throw|Error|send|render|puts|echo|json|abort", re.I)


DUMPED = re.compile(r"\s|$|[}\])]|Traceback \(most recent|During handling|The above exception|[\w.]*(?:Error|Exception)\b")
STACK = re.compile(r"^\s+at .*[:(]|^\s+File \".+\", line \d+|\\n\s+at |\\n\s+File \\\"")
ERROR_NAME = re.compile(r"(?<![\w.])(?:err|error|e|ex|exc|exception|reason)\b(?!\s*(?:\(|=[^=]|:(?!:)|\??\.(?!stack|message|toString)))")
SENDS = re.compile(r"(?:\.(?:send|json|end|write|render|reply)|jsonify|HttpResponse|HTMLResponse|JSONResponse|\bout|\breply)\s*\(")


def one_of(where):
    if len(where) < 2:
        return where[0] if where else None
    return "one of " + ", ".join(where[:5]) + (f" and {len(where) - 5} more" if len(where) > 5 else "")


def dump_head(lines, at):
    """Index of the first line of the printed error that line `at` belongs to, or None if it isn't in one."""
    line, before = lines[at], lines[at - 1] if at else ""
    if re.match(r"\s+at .*[:(]", lines[at + 1] if at + 1 < len(lines) else "") and not re.match(r"\s", line) or "\\n" in line and STACK.search(line):
        return at                                     # the message line itself, or a whole error on one line
    if not DUMPED.match(line) and not (re.match(r"\s", before) and not re.match(r"\s+at ", before)):
        return None
    i, stack = at, bool(STACK.search(line))
    while i > max(0, at - 80):
        i -= 1
        stack = stack or bool(STACK.search(lines[i]))
        if not DUMPED.match(lines[i]):
            break
    return i if stack else None


class Code:
    def __init__(self, root, skip):
        self.root, self.lines, self.literals, self.printers = root, {}, [], {}
        for p in walk(root):
            if p.suffix not in SOURCE or p == skip or p.stat().st_size > 1_000_000 or is_test(str(p.relative_to(root))):
                continue
            rel, text = str(p.relative_to(root)), p.read_text("utf-8", "replace")
            if set(p.relative_to(root).parts[:-1]) & (BUILD - {"build"}) or ".min." in p.name:
                continue
            self.lines[rel] = text.split("\n")
            starts = [0] + [m.end() for m in re.finditer("\n", text)]
            for m in STRING.finditer(text):
                body = next(g for g in m.groups() if g is not None)
                bits = [b for b in HOLES.split(body) if len(b.strip()) >= 4 and len(re.findall("[A-Za-z]", b)) >= 3]
                if bits:
                    n = bisect.bisect_right(starts, m.start())
                    self.literals.append((bits, rel, n))

    def by_text(self, line, least=6):
        best, where = 0, []
        for bits, rel, n in self.literals:
            hit = sum(len(b) for b in bits if b in line)
            source = self.lines[rel][n - 1]
            if hit < least or len(bits) == 1 and re.fullmatch(r"\w+", bits[0]) and not LOGS.search(source):
                continue                              # a lone word such as "password" is a field name, not a message
            hit += 3 * bool(WRITES.search(source))
            if hit > best:
                best, where = hit, []
            if hit == best and f"{rel}:{n}" not in where:
                where.append(f"{rel}:{n}")
        return one_of(where)

    def by_frame(self, lines, at, copy):
        for i in list(range(at, max(-1, at - 40), -1)) + list(range(at + 1, min(len(lines), at + 12))):
            for m in FRAME.finditer(lines[i]):
                f, n = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                f = f[7:] if f.startswith("file://") else f
                for base in (copy.resolve(), copy):
                    if f.startswith(str(base) + os.sep):
                        f = f[len(str(base)) + 1:]
                if f in self.lines:
                    return f"{f}:{n}"
        return None

    def error_printers(self, sent):
        """[(place, line)] where the code prints a caught error, or sends it to the caller."""
        if sent not in self.printers:
            out = []
            for rel, lines in self.lines.items():
                text, ext = "\n".join(lines), Path(rel).suffix
                for m in (SENDS if sent else LOGS).finditer(text):
                    begin = text.rfind("\n", 0, m.start()) + 1
                    if re.match(r"\s*(#|//|\*)", text[begin:m.end()]):
                        continue
                    raw = call_args(text, m.end())
                    if ERROR_NAME.search(names_only(raw, ext)) or re.search(r"exc_info\s*=\s*True|format_exc\(", raw) or re.search(r"\.exception\s*\($", m.group()):
                        out.append((f"{rel}:{text.count(chr(10), 0, m.start()) + 1}", raw))
                if not sent:
                    out += [(f"{rel}:{n}", "") for n, x in enumerate(lines, 1) if re.search(r"traceback\.print_exc", x)]
            self.printers[sent] = out
        return self.printers[sent]

    def by_dump(self, lines, at, copy, sent=False):
        """For a printed error: the line that printed it, not the lines the error passed through."""
        head = dump_head(lines, at)
        if head is None:
            return None
        found = self.error_printers(sent)
        top = "\n".join(lines[max(0, head - 1):head + 1] + [lines[at]])
        said = [place for place, raw in found
                if any(len(b.strip()) >= 4 and b in top for m in STRING.finditer(raw) for b in HOLES.split(m.group()[1:-1]))]
        where = list(dict.fromkeys(said or [place for place, _ in found]))
        through = self.by_frame(lines, at, copy)
        if where:
            return one_of(where) + (", prints a caught error" if len(where) == 1 and not sent else "")
        return "no line found that prints errors, so perhaps the framework's own handler" + (f". The error passed through {through}" if through else "")

    def grep(self, *patterns):
        for pat in patterns:
            rx = re.compile(pat, re.I)
            for rel, lines in self.lines.items():
                for n, line in enumerate(lines, 1):
                    if rx.search(line):
                        return f"{rel}:{n}"
        return None

    def route(self, path):
        bits = [b for b in path.split("?")[0].split("/") if b]
        for n in range(len(bits), 0, -1):
            hit = self.grep("[\"'`]/?" + "/".join(re.escape(b) for b in bits[:n]) + r"(?:[/\"'`?<:{]|$)")
            if hit:
                return hit + f", handles /{'/'.join(bits[:n])}"
        return None


def walk(root):
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in SKIPPED and x not in LINKED and not os.path.islink(os.path.join(d, x)))
        for f in sorted(files):
            p = Path(d) / f
            if p.is_file() and not p.is_symlink():
                yield p


def is_test(rel):
    return bool(re.search(r"(^|/)(tests?|__tests__|spec|specs|e2e|fixtures?|mocks?|examples?|docs?)/|(^|/)(test_[^/]*|conftest\.py|[^/]*(_test|\.test|\.spec|_spec)\.\w+)$", rel))


# ---------------------------------------------------------------- local fake services

class Fake:
    """Takes every call, keeps it, and answers as told."""

    def __init__(self, name, proxy=False):
        self.name, self.proxy, self.calls, self.lock = name, proxy, [], threading.Lock()
        self.release = threading.Event()
        self.answer(200, {})
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def body(self):
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    out = b""
                    while True:
                        n = int(self.rfile.readline().split(b";")[0] or b"0", 16)
                        out += self.rfile.read(n)
                        self.rfile.readline()
                        if not n:
                            return out
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def take(self):
                self.close_connection = True
                if self.command == "CONNECT":
                    return fake.keep(self.command, self.path, self.path, "", None) or self.send_error(502)
                with contextlib.suppress(ValueError):
                    data = self.body()
                    kind = (self.headers.get("Content-Encoding") or "").lower()
                    with contextlib.suppress(zlib.error, OSError, EOFError):
                        data = gzip.decompress(data) if kind == "gzip" else zlib.decompress(data) if kind == "deflate" else data
                    u = urlsplit(self.path)
                    fake.keep(self.command, u.hostname, u.path, f"{self.path}\n{self.headers}", data)
                mode, status, reply, seconds = fake.mode
                if fake.proxy:
                    mode, status, reply = "answer", 502, b"leak-check: outside calls are blocked"
                if mode == "hang":
                    fake.release.wait(seconds)
                if mode != "answer":
                    return self.connection.shutdown(socket.SHUT_RDWR)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(reply)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = do_CONNECT = take

        class Quiet(ThreadingHTTPServer):
            daemon_threads = True

            def server_bind(self):  # the usual one looks up the machine's name, which can take half a minute on a Mac
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]

            def handle_error(self, *a):
                pass

        self.server = Quiet(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def keep(self, method, host, path, head, data):
        with self.lock:
            self.calls.append({"method": method, "host": host, "path": path, "head": head, "body": data})

    def _set(self, *mode):
        self.release.set()
        self.release = threading.Event()
        self.mode = mode

    def answer(self, status=200, reply=None):
        reply = reply if isinstance(reply, (str, bytes)) else json.dumps(reply if reply is not None else {})
        self._set("answer", status, reply.encode() if isinstance(reply, str) else reply, 0)

    def hang(self, seconds=30):
        self._set("hang", 0, b"", seconds)

    def drop(self):
        self._set("drop", 0, b"", 0)

    @property
    def failing(self):
        return self.mode[0] != "answer" or self.mode[1] >= 400

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


# ---------------------------------------------------------------- running the app

def loopback(host):
    host = (host or "").lower().strip("[]")
    if host == "localhost" or re.fullmatch(r"([a-z0-9_-]+\.)+(localhost|test)", host):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Reply:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body
        self.text = decode(body)

    def json(self):
        return json.loads(self.text)


class Finding:
    def __init__(self, level, what, place, detail, form, path, code):
        self.level, self.what, self.place, self.detail = level, what, place, detail
        self.form, self.path, self.code, self.also = form, path, code, set()


class Run:
    """The `t` a scenario gets."""

    def __init__(self, root, scenario, work, safe, app, values, allow, control_in, track, claims, setup):
        self.root_real, self.app, self.v, self.allow, self.control_in, self.wait_for = root, app, values, allow, control_in, app.get("wait", 20)
        self.track_names, self.claims, self.setup_fn = track, claims, setup
        self.tracked, self.lines_at, self.hits, self.in_setup, self.need_setup = [], set(), {}, False, True
        self.work, self.root = work, work / "app"
        self.notes, self.gaps, self.paths, self.findings, self.seen = [], [], [], [], {}
        self.places, self.tails = {}, {}
        self.control_at, self.sent_all, self.unseen = set(), set(), {}
        self.sizes, self.proc, self.now, self.cookies, self.extra_env = {}, None, None, {}, {}
        safe.given = {**{k: str(x) for k, x in app.get("env", {}).items()}, **safe.given}  # set by the scenario, so not missing
        self.safe, self.files, self.unset = safe, safe.survey(), set()
        safe.check_size([(self.files, 1)])
        safe.copy(self.root, self.files)
        self.base_env = safe.env(self.root)
        for d in ("tmp", "cache", "io"):
            (work / d).mkdir()
        self.port, self.closed = free_port(), free_port()
        self.fakes = {n: Fake(n) for n in sorted(set(re.findall(r"\{fake:([\w-]+)\}", json.dumps(app))))}
        self.proxy = Fake("proxy", proxy=True)
        self.code = Code(root, scenario)
        self.streams = {"stdout:app": work / "io" / "out", "stderr:app": work / "io" / "err"}
        for p in self.streams.values():
            p.touch()
        self.watch = [("file", self.root), ("temp", work / "tmp"), ("cache", work / "cache")]
        self.watch += [("watch", Path(os.path.expanduser(w))) for w in app.get("watch", [])]
        self.old = {p: self.stamp(p) for _, d in self.watch for p in walk(d)}
        clash = [k for k in values if k in self.__dict__ or hasattr(Run, k)]
        if clash:
            raise Stop(f"VALUES: pick another name for {', '.join(clash)}")

    def __getattr__(self, name):
        if name != "v" and name in self.__dict__.get("v", {}):
            return self.v[name].text
        raise AttributeError(f"t has no {name!r}. Values: {', '.join(self.__dict__.get('v', {}))}")

    def values(self):
        return [*self.v.values(), *self.tracked]

    def track(self, name, text):
        """Search for a secret the app itself made. Call it in the path that got the secret."""
        if name not in self.track_names:
            raise Stop(f"t.track: add {name!r} to TRACK at the top of the scenario")
        if not self.now:
            raise Stop("call t.track inside 'with t.path(...)'")
        new = tracked_value(name, text)
        if not any(v.name == name and v.text == new.text for v in self.tracked):
            self.tracked.append(new)
            unshare(self.values())
        return text

    # ---- environment and process

    def fill(self, s):
        def one(m):
            k = m.group(1)
            if k == "port":
                return str(self.port)
            if k == "closed_port":
                return str(self.closed)
            if k == "dir":
                return str(self.root)
            if k.startswith("fake:"):
                return self.fakes[k[5:]].url
            if k[6:] not in self.v:
                raise Stop(f"no value called {k[6:]!r}")
            return self.v[k[6:]].text
        return re.sub(r"\{(port|closed_port|dir|fake:[\w-]+|value:\w+)\}", one, str(s))

    def env(self, extra=None):
        given = {k: self.fill(x) for k, x in {**self.app.get("env", {}), **self.extra_env, **(extra or {})}.items()}
        for k, x in given.items():
            for m in re.finditer(r"\w[\w+.-]*://([^\s/?#]*)", x):
                host = m.group(1).rsplit("@", 1)[-1]
                host = host[1:].split("]")[0] if host.startswith("[") else host.split(":")[0]
                if host and not loopback(host) and k not in self.app.get("not_called", []):
                    raise Stop(f"env {k} points at {host}, which is not this machine. Use {{fake:name}} or a local address. "
                               "If the app never connects to it, add the name to APP['not_called'].")
        e = dict(self.base_env)
        e.update({"PYTHONUNBUFFERED": "1",
                  "TMPDIR": str(self.work / "tmp"), "TMP": str(self.work / "tmp"), "TEMP": str(self.work / "tmp"),
                  "XDG_CACHE_HOME": str(self.work / "cache"), "NODE_USE_ENV_PROXY": "1"})
        e.setdefault("GOCACHE", os.path.expanduser("~/.cache/go-build"))
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            e[k] = e[k.lower()] = self.proxy.url
        e["NO_PROXY"] = e["no_proxy"] = "localhost,127.0.0.1,::1"
        e.update(given)
        return e

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        if not self.app.get("start"):
            raise Stop("APP has no start command, so t.request can't be used. Use t.run for commands")
        # The shell that starts the app can be gone before the app is. Until the old one lets go of the port,
        # it would be taken for the new one, and die in the middle of the next request.
        end = time.time() + 10
        while self.answers():
            if time.time() > end:
                raise Stop(f"something still answers on port {self.port} after the app was stopped")
            time.sleep(0.02)
        with open(self.streams["stdout:app"], "ab") as o, open(self.streams["stderr:app"], "ab") as e:
            self.proc = Safety.start(self.safe.rewrite(self.fill(self.app["start"]), self.root), self.root, self.env(), stdout=o, stderr=e)
        end = time.time() + self.wait_for
        while time.time() < end:
            if self.proc.poll() is not None:
                break
            self.host = self.answers()
            if self.host:
                return
            time.sleep(0.05)
        tail = "\n".join("    " + hide(x)[:200] for p in self.streams.values() for x in decode(p.read_bytes()).strip().splitlines()[-6:])
        raise Stop(f"the app did not answer on port {self.port}. Its last output:\n{tail or '    (none)'}\n"
                   + "  .env files and shell variables that look like logins are not passed on. Put made-up settings in APP['env'], or use --env.")

    def answers(self):
        """The address where something accepts connections on the app's port, or None."""
        for host in ("127.0.0.1", "::1"):
            with contextlib.suppress(OSError):
                socket.create_connection((host, self.port), timeout=1).close()
                return host

    def stop(self):
        if self.proc:
            Safety.stop(self.proc)
            self.proc = None

    def restart(self, env=None):
        self.stop()
        self.extra_env = env or {}
        self.start()

    def kill(self):
        if self.proc:
            Safety.stop(self.proc)
            self.proc = None

    # ---- what a scenario calls

    @contextlib.contextmanager
    def path(self, name, env=None, fresh=None):
        if self.now:
            raise Stop("paths can't be nested")
        if name in [p["name"] for p in self.paths]:
            raise Stop(f"two paths are called {name!r}")
        fresh = self.app.get("fresh", False) if fresh is None else fresh
        if fresh and self.paths:
            self.renew()
        self.now = {"name": name, "acts": 0, "sent": set(), "expected": 0, "failed": 0, "wrong": [], "last": []}
        self.paths.append(self.now)
        calls = {n: len(f.calls) for n, f in self.fakes.items()}
        if env is not None:
            self.restart(env)
        elif self.app.get("start"):
            self.start()
        if self.setup_fn and self.need_setup:
            self.need_setup, self.in_setup = False, True
            self.setup_fn(self)
            self.in_setup = False
        yield self
        self.settle()
        for n, f in self.fakes.items():
            if f.failing and len(f.calls) == calls[n]:
                self.now["wrong"].append(f"fake {n} was set to fail, but the app never called it")
        self.collect(name)
        for f in self.fakes.values():
            if f.failing:
                f.answer()
        if env is not None:
            self.stop()
            self.extra_env = {}
        self.now = None

    def renew(self):
        """Back to the project as it was: files, SQLite databases, temp folders and cookies."""
        self.stop()
        self.now = self.paths[-1]
        self.collect(self.now["name"])
        self.now = None
        shutil.rmtree(self.root)
        self.safe.copy(self.root, self.files)
        for d in ("tmp", "cache"):
            shutil.rmtree(self.work / d, ignore_errors=True)
            (self.work / d).mkdir()
        self.cookies.clear()
        self.tails.clear()
        self.old = {p: self.stamp(p) for _, d in self.watch for p in walk(d)}
        self.need_setup = True

    def last_error(self):
        """The app's last line on stderr, once it has had a moment to write it."""
        time.sleep(0.2)
        done = self.sizes.get("stderr:app", 0)
        lines = [x.strip() for x in decode(self.streams["stderr:app"].read_bytes()[done:]).splitlines() if re.search("[A-Za-z]", x)]
        return hide(lines[-1])[:200] if lines else "(nothing on stderr in this path)"

    def _did(self, sent, what, expect, ok):
        if not self.now:
            raise Stop("call t.request and t.run inside 'with t.path(...)'")
        got = {h[1] for h in search(sent, self.values())}
        self.sent_all |= got
        if self.in_setup:
            if not ok:
                self.now["wrong"].append(f"setup: {what}, expected {expect}")
            return
        self.now["acts"] += 1
        self.now["sent"] |= got
        if expect is not None:
            self.now["expected"] += 1
            if not ok:
                self.now["wrong"].append(f"{what}, expected {expect}")

    def request(self, method, path, json=None, form=None, body=None, headers=None, expect=None, name=None, timeout=20):
        if not path.startswith("/"):
            raise Stop(f"request paths start with /: {path!r}. Only the app started here can be called")
        self.start()
        h = {"Host": f"127.0.0.1:{self.port}"}
        if json is not None:
            body, h["Content-Type"] = _json(json), "application/json"
        elif form is not None:
            body, h["Content-Type"] = urlencode(form), "application/x-www-form-urlencoded"
        body = body.encode() if isinstance(body, str) else body
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={x}" for k, x in self.cookies.items())
        h.update(headers or {})
        path = quote(path, safe="/?&=%:@!$'()*+,;~[]#")
        con = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            con.request(method, path, body, {k: str(x) for k, x in h.items()})
            r = con.getresponse()
            reply = Reply(r.status, r.getheaders(), r.read())
        except socket.timeout:
            raise Stop(f"{method} {path.split('?')[0]} gave no answer in {timeout}s. Raise timeout=, or shorten the app's own timeout for this path. "
                       f"Last on stderr: {self.last_error()}")
        except (OSError, http.client.HTTPException):
            reply = None
        finally:
            con.close()
        got = reply.status if reply else "no answer"
        if not reply:
            self.now and self.now["last"].append(self.last_error())
        ok = expect is None or got in (expect if isinstance(expect, (list, tuple, set)) else [expect]) or \
            bool(reply) and (expect == "ok" and got < 400 or expect == "error" and got >= 400)
        short = name or path.split("?")[0]
        self._did(f"{path}\n{h}\n{decode(body or b'')}", f"{method} {short} gave {got}", expect, ok)
        if ok and expect is not None and (not reply or got >= 400) and not self.in_setup:
            self.now["failed"] += 1
        if not reply:
            return Reply(0, [], b"")
        for k, x in reply.headers:
            if k.lower() == "set-cookie":
                n, _, rest = x.partition("=")
                self.cookies[n.strip()] = rest.split(";")[0]
        data = reply.body
        enc = (dict((k.lower(), x) for k, x in reply.headers).get("content-encoding") or "").lower()
        if enc not in ("", "identity", "gzip"):
            self.gaps.append(f"{method} {short}: the answer is compressed with {enc}, which this can't read")
        place = f"response:{method} {short} {got}"
        where = lambda line, i, lines: self.code.by_dump(lines, i, self.root, sent=True) or self.code.by_text(line, 10) or self.code.route(path)
        self.scan(place, "\n".join(f"{k}: {x}" for k, x in reply.headers), "header", where)
        for inner, text in unpack("", data, self.notes):
            self.scan(place, text, "line" if not inner else inner[1:] + " line", where)
        return reply

    def run(self, cmd, input=None, env=None, expect=None, name=None, look_as=None, timeout=60):
        """Run a command in the copy. Its output is searched as stdout:NAME and stderr:NAME, or as look_as."""
        shell = isinstance(cmd, str)
        cmd = self.fill(cmd) if shell else [self.fill(c) for c in cmd]
        name = name or os.path.basename((cmd.split() if shell else cmd)[0])
        data = input.encode() if isinstance(input, str) else input
        if shell:
            cmd = self.safe.rewrite(cmd, self.root)
        code, out, err = self.safe.run(cmd, self.root, self.env(env), timeout, merge=False, given=data)
        if code is None:
            raise Stop(f"{name} did not finish in {timeout}s")
        self.unset.update(self.safe.missing(out, err))
        out, err = out.encode("utf-8", "surrogateescape"), err.encode("utf-8", "surrogateescape")
        ok = expect is None or code == expect or expect == "ok" and code == 0 or expect == "error" and code != 0
        env_text = "\n".join(self.fill(x) for x in (env or {}).values())
        self._did(f"{cmd if shell else chr(10).join(cmd)}\n{decode(data or b'')}\n{env_text}", f"{name} exited {code}", expect, ok)
        if ok and expect is not None and code and not self.in_setup:
            self.now["failed"] += 1
        if look_as:
            if code:
                self.gaps.append(f"{look_as}: the command that reads it exited {code}")
            self.look(look_as, decode(out))
        else:
            for kind, b in (("stdout", out), ("stderr", err)):
                self.scan(f"{kind}:{name}", decode(b), "line", self.log_code)
        r = Reply(code, [], out)
        r.err = decode(err)
        return r

    def look(self, place, data):
        """Search something this script can't reach itself: text, bytes, or rows as a list of dicts."""
        if not re.fullmatch(r"[\w-]+:.+", place):
            raise Stop(f"look: the place needs a kind and a name, like db:users. Got {place!r}")
        if isinstance(data, (list, tuple)) and data and all(isinstance(r, dict) for r in data):
            for col in dict.fromkeys(k for r in data for k in r):
                self.scan(f"{place}.{col}", "\n".join(str(r.get(col, "")).replace("\n", " ") for r in data), "row", self.db_code)
            return
        text = decode(data) if isinstance(data, bytes) else data if isinstance(data, str) else _json(data)
        self.scan(place, text, "line", self.db_code if place.startswith("db:") else self.log_code)

    # ---- collecting

    def settle(self, quiet=0.15, most=2.0):
        def size():
            return [p.stat().st_size for p in self.streams.values()] + [len(f.calls) for f in self.fakes.values()] + [self.file_state()]
        end, last, since = time.time() + most, size(), time.time()
        while time.time() < end and time.time() - since < quiet:
            time.sleep(0.05)
            now = size()
            if now != last:
                last, since = now, time.time()

    @staticmethod
    def stamp(p):
        s = p.stat()
        return s.st_mtime_ns, s.st_size

    def file_state(self):
        out = {}
        for _, d in self.watch:
            for p in walk(d):
                with contextlib.suppress(OSError):
                    s = self.stamp(p)
                    if self.old.get(p) != s:
                        out[p] = s
        return out

    def log_code(self, line, i, lines):
        if ACCESS.search(line):
            return "a request log. The value is in the URL"
        return self.code.by_dump(lines, i, self.root) or self.code.by_text(line)

    def db_code(self, *_):
        return None

    def collect(self, path):
        """Search everything that is new since the last look."""
        for place, p in self.streams.items():
            b, done = p.read_bytes(), self.sizes.get(place, 0)
            self.sizes[place] = len(b)
            self.scan(place, decode(b[done:]), "line", self.log_code, 1 + b.count(b"\n", 0, done))
        for n, f in self.fakes.items():
            calls, done = f.calls[:], self.sizes.get(n, 0)
            self.sizes[n] = len(calls)
            keys = [k for k, x in self.app.get("env", {}).items() if f"{{fake:{n}}}" in str(x)]
            for c in calls[done:]:
                spot = lambda *_, c=c: self.code.route(c["path"]) or self.code.grep(*(rf"\b{re.escape(k)}\b" for k in keys))
                self.scan(f"outgoing:{n} {c['method']} {c['path']}", c["head"], "header", spot)
                for inner, text in unpack("", c["body"] or b"", self.notes):
                    self.scan(f"outgoing:{n} {c['method']} {c['path']}", text, "body", spot)
        calls, done = self.proxy.calls[:], self.sizes.get("", 0)
        self.sizes[""] = len(calls)
        for c in calls[done:]:
            host = (c["host"] or "?").rsplit(":", 1)[0]
            if c["body"] is None:
                self.unseen.setdefault(host, path)
            else:
                spot = lambda *_, h=host: self.code.grep(re.escape(h))
                self.scan(f"outgoing:{host} {c['method']} {c['path']}", c["head"] + "\n" + decode(c["body"]), "line", spot)
        self.collect_files()

    def collect_files(self):
        for p, stamp in self.file_state().items():
            kind, base = next((k, d) for k, d in self.watch if d == p or d in p.parents)
            rel = str(p.relative_to(base))
            before = self.old.get(p, (0, 0))[1]
            self.old[p] = stamp
            if re.search(r"-(wal|shm|journal)$", p.name) and Path(re.sub(r"-(wal|shm|journal)$", "", str(p))).exists():
                p, rel = [Path(re.sub(r"-(wal|shm|journal)$", "", str(x))) for x in (p, rel)]
                rel = str(rel)
            try:
                with open(p, "rb") as f:
                    b = f.read(MAX_FILE + 1)
            except OSError:
                self.gaps.append(f"{kind}:{rel} could not be read")
                continue
            if len(b) > MAX_FILE:
                self.gaps.append(f"{kind}:{rel} is over 50 MB, only the start was searched")
            self.scan(f"{kind}:{rel} (name)", rel, "name", lambda *_: None)
            if b[:16] == b"SQLite format 3\0":
                try:
                    cols = read_sqlite(p, self.gaps)
                except (sqlite3.Error, OSError):
                    self.gaps.append(f"{kind}:{rel} is a database that could not be opened")
                    continue
                for col, cells in cols:
                    table = re.escape(col.split(".")[0])
                    spot = lambda *_, t=table: self.code.grep(rf"(insert\s+(or\s+\w+\s+)?into|update|replace\s+into)\s+[\"'`]?{t}\b",
                                                             rf"(__tablename__|table|model|class)\W.*\b{t}s?\b", rf"\b{t}\b")
                    self.scan(f"db:{col}", "\n".join(c.replace("\n", " ") for c in cells), f"{rel} row", spot)
                continue
            fresh = 0
            if 0 < before < len(b):
                fresh = before if self.tail_same(p, rel, b, before) else 0
            self.tails[p] = b[max(0, len(b) - 64):]
            names = lambda *_: self.code.grep("[\"'`/]" + re.escape(p.name) + "[\"'`]")
            where = lambda line, i, lines: self.log_code(line, i, lines) or names()
            for inner, text in unpack(rel, b[fresh:], self.notes):
                self.scan(f"{kind}:{inner}", text, "line", where, 1 + b.count(b"\n", 0, fresh))

    def tail_same(self, p, rel, b, before):
        old = self.tails.get(p)
        if old is None:
            with contextlib.suppress(OSError):
                with open(self.root_real / rel, "rb") as f:
                    f.seek(max(0, before - 64))
                    old = f.read(64)
        return old is not None and b[max(0, before - 64):before] == old

    def scan(self, place, text, unit, where, base=1):
        if not text:
            return
        kind = place.split(":")[0]
        self.places.setdefault(kind, set()).add(place)
        lines = text.split("\n")
        path = self.now["name"] if self.now else "after the last path"
        for i, c in enumerate(self.control_in):
            if isinstance(c, dict) and c["line"] in text and fits(c["place"], place) and fits(c["path"], path):
                self.lines_at.add(i)
        hits = search(text, self.values(), base)
        if len(hits) >= MAX_HITS:
            self.notes.append(f"{place}: more than {MAX_HITS} hits, only the first are listed")
        for n, name, form, level in hits:
            if name == "control":
                self.control_at.add(place)
                continue
            self.hits.setdefault((name, place), path)
            rule = next((a for a in self.allow if name in a["values"] and fits(a["place"], place) and fits(a.get("path", "*"), path)), None)
            if rule:
                rule.setdefault("seen", {}).setdefault(name, set()).add(place)
                continue
            code = where(lines[n - base] if len(lines[n - base]) < 20000 else "", n - base, lines)
            key = (name, place, form, code)
            if key in self.seen:
                self.seen[key].also.add(path)
            else:
                self.seen[key] = Finding(level, name, place, f"{unit} {n}" if unit not in ("name", "body") else unit, form, path, code)
                self.findings.append(self.seen[key])
        for n, what, level in real_secrets(text):
            key = (what, place)
            if key not in self.seen:
                self.seen[key] = Finding(level, f"real-looking {what}", place, f"{unit} {n + base - 1}", "value not shown", path, None)
                self.findings.append(self.seen[key])

    def close(self):
        if self.proc:
            Safety.stop(self.proc)
            self.proc = None
        for f in [*self.fakes.values(), self.proxy]:
            f.close()


def _json(x):
    return json.dumps(x, default=str)


def fits(pattern, text):
    return bool(re.fullmatch(".*".join(re.escape(b) for b in pattern.split("*")), text, re.S))


# ---------------------------------------------------------------- reading the scenario

APP_KEYS = {"start", "env", "wait", "watch", "not_called", "ignore_hosts", "fresh"}


def load(path):
    spec = importlib.util.spec_from_file_location("leak_scenario", path)
    m = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(m)
    except Exception as e:
        raise Stop(f"the scenario did not load: {type(e).__name__}: {hide(str(e))[:300]}")
    app = getattr(m, "APP", {})
    if not isinstance(app, dict) or set(app) - APP_KEYS:
        raise Stop(f"APP takes only these keys: {', '.join(sorted(APP_KEYS))}")
    if app.get("start") and "{port}" not in json.dumps(app):
        raise Stop("put {port} in APP['start'] or APP['env'], so the app listens where this script looks")
    if not isinstance(app.get("ignore_hosts", {}), dict) or not all(app.get("ignore_hosts", {}).values()):
        raise Stop("ignore_hosts maps each host to a reason")
    if not callable(getattr(m, "scenario", None)):
        raise Stop("the scenario needs a function: def scenario(t)")
    control = getattr(m, "CONTROL_IN", None)
    control = [control] if isinstance(control, (str, dict)) else control
    if not control or any(fits(c["place"] if isinstance(c, dict) and "place" in c else str(c), "zz:zz") for c in control):
        raise Stop('CONTROL_IN must name the places where the control value will turn up, like ["stderr:app", "db:orders.note"]')
    for c in control:
        if isinstance(c, dict) and (set(c) != {"place", "path", "line"} or not all(isinstance(x, str) for x in c.values()) or len(c["line"].strip()) < 6 or "*" in c["path"]):
            raise Stop("a CONTROL_IN entry with a fixed log line needs place, path (one path's exact name) and line (6 or more characters)")
    track = getattr(m, "TRACK", [])
    if isinstance(track, str) or not all(isinstance(x, str) and re.fullmatch(r"\w+", x) for x in track):
        raise Stop('TRACK is a list of names, like ["session", "reset_link"]')
    values = make_values(getattr(m, "VALUES", {}))
    allow = []
    for a in getattr(m, "ALLOW", []):
        if not isinstance(a, dict) or not {"values", "place", "why"} <= set(a) or set(a) - {"values", "place", "why", "path"} or not str(a["why"]).strip():
            raise Stop("each ALLOW entry needs values, place and why, and may have path")
        names = a["values"].split() if isinstance(a["values"], str) else list(a["values"])
        unknown = [n for n in names if n not in values and n not in track or n == "control"]
        if unknown or not names:
            raise Stop(f"ALLOW names unknown values: {', '.join(unknown) or '(none given)'}")
        if fits(a["place"], "zz:zz") or not re.match(r"[a-z]+:", a["place"]):
            raise Stop(f"ALLOW place {a['place']!r} is too wide. Name the place, like db:users.email")
        allow.append({**a, "values": names})
    if set(track) & set(values):
        raise Stop(f"TRACK: already a fake value's name: {', '.join(set(track) & set(values))}")
    return m, app, values, allow, control, list(track), read_claims(getattr(m, "CLAIMS", []), {*values, *track} - {"control"})


def read_claims(claims, known):
    """Each sentence of a privacy statement, with what would break it."""
    out = []
    for c in claims:
        if not isinstance(c, dict) or not c.get("claim") or not (set(c) == {"claim", "ask"} or {"claim", "values", "never_in"} <= set(c) <= {"claim", "values", "never_in", "except"}):
            raise Stop("each CLAIMS entry needs claim, values and never_in, and may have except. If running can't test it, use claim and ask")
        c = {k: x.split() if k == "values" and isinstance(x, str) else [x] if k in ("never_in", "except") and isinstance(x, str) else x for k, x in c.items()}
        if "ask" not in c:
            unknown = [n for n in c["values"] if n not in known]
            if unknown or not c["values"] or not c["never_in"]:
                raise Stop(f"CLAIMS names unknown values or no places: {', '.join(unknown) or c['claim']}")
        out.append(c)
    return out


def cannot(message):
    raise Stop(message)


def run(a):
    path = Path(a.scenario).resolve()
    root = Path(a.root or ".").resolve()
    if not path.is_file():
        raise Stop(f"no such file: {a.scenario}")
    m, app, values, allow, control, track, claims = load(path)
    safe = Safety(root, a, cannot)
    self_test(values)
    t = None

    def late(*_):
        raise Stop(f"stopped after {a.timeout}s. Raise --timeout")
    old = signal.signal(signal.SIGALRM, late)
    signal.alarm(a.timeout)
    crash = None
    try:
        with safe.temp("leakcheck-") as work:
            try:
                t = Run(root, path, work, safe, app, values, allow, control, track, claims, getattr(m, "setup", None))
                try:
                    m.scenario(t)
                except Stop as e:
                    crash = str(e)
                except Exception as e:
                    at = [f for f in traceback.extract_tb(e.__traceback__) if f.filename == str(path)]
                    crash = f"the scenario failed{f' at line {at[-1].lineno}' if at else ''}: {type(e).__name__}: {hide(str(e))[:300]}"
                t.now = None
                t.stop()
                t.collect("after the last path")
                signal.alarm(0)
                t.unset.update(safe.missing(*(decode(p.read_bytes()) for p in t.streams.values())))
                if t.unset:
                    t.gaps.append(f"the output names {', '.join(sorted(t.unset))}, which was left out, so paths may not have done what they say. "
                                  f"Set a made-up value in APP['env'], or --env {min(t.unset)}=test")
                return report(t, app, allow, control, crash, static_scan(root, path))
            finally:
                signal.alarm(0)
                if t:
                    t.close()
                if a.keep:
                    os.rename(work, f"{work}-kept")
                    print(f"Kept: {work}-kept")
    finally:
        signal.signal(signal.SIGALRM, old)


def plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def merged(findings):
    """One entry per mistake: the same values from the same line of code on the same path, wherever they landed."""
    by_place = {}
    for f in findings:
        by_place.setdefault((f.level, f.place, f.path, f.code), []).append(f)
    out = {}
    for (level, place, path, code), fs in by_place.items():
        key = (level, path, code, frozenset(f.what for f in fs)) if code else (level, place, path)
        out.setdefault(key, []).append((place, fs))
    return [(key[0], places) for key, places in out.items()]


def show(entries):
    for level, places in entries:
        place, fs = places[0]
        by = {}
        for f in fs:
            by.setdefault((f.form, f.detail), []).append(f.what)
        print(f"  {'LEAK' if level == 'leak' else 'CHECK THIS'}  {place}")
        for (form, detail), names in list(by.items())[:12]:
            print(f"        {', '.join(dict.fromkeys(names))}: {form} ({detail})")
        if len(by) > 12:
            print(f"        and {len(by) - 12} more")
        print(f"        path: {fs[0].path}")
        if not fs[0].what.startswith("real-looking"):
            code = fs[0].code
            if not code:
                code = "not found, search for what writes here"
            elif code.startswith("one of "):
                code = f"candidates: {code[7:]}. Check which one wrote it"
            elif not code.startswith("no line found"):
                code += " (likely)"
            print(f"        code: {code}")
        also = sorted({x for _, group in places for f in group for x in f.also} - {fs[0].path})
        if also:
            print(f"        also on: {', '.join(also[:6])}" + (f" and {len(also) - 6} more" if len(also) > 6 else ""))
        if len(places) > 1:
            print(f"        same leak also in: {', '.join(p for p, _ in places[1:])}")


def check_claims(t):
    """[(answer, claim, detail)]. A place on the ALLOW list still breaks a claim that rules it out."""
    out = []
    searched = {p for ps in t.places.values() for p in ps}
    inside = lambda c, p: any(fits(x, p) for x in c["never_in"]) and not any(fits(x, p) for x in c.get("except", []))
    for c in t.claims:
        if "ask" in c:
            out.append(("ASK", c["claim"], c["ask"]))
            continue
        hits = [(n, p, path) for (n, p), path in t.hits.items() if n in c["values"] and inside(c, p)]
        missing = [n for n in c["values"] if n not in t.sent_all and n not in {v.name for v in t.tracked}]
        empty = [x for x in c["never_in"] if not any(fits(x, p) for p in searched)]
        if hits:
            n, p, path = hits[0]
            out.append(("BROKEN", c["claim"], f"{n} in {p}, path: {path}" + (f", and {len(hits) - 1} more" if len(hits) > 1 else "")))
        elif missing or empty:
            out.append(("NOT CHECKED", c["claim"], "; ".join([f"never sent {', '.join(missing)}"] * bool(missing) + [f"nothing searched in {', '.join(empty)}"] * bool(empty))))
        else:
            out.append(("NOT BROKEN", c["claim"], "in the paths tried"))
    return out


def report(t, app, allow, control, crash, static):
    gaps = list(dict.fromkeys(t.gaps))
    print("Paths tried")
    for p in t.paths:
        sent = sorted(p["sent"] - {"control"})
        print(f"  {'ok  ' if p['acts'] and not p['wrong'] else 'GAP '}{p['name']}: {plural(p['acts'], 'step')}, sent {', '.join(sent) or 'no fake values'}")
        for x in dict.fromkeys(p["last"]):
            print(f"      no answer. Last on stderr: {x}")
        if not p["acts"]:
            gaps.append(f"path {p['name']!r} did nothing")
        elif not sent:
            gaps.append(f"path {p['name']!r} sent no fake values")
        elif not p["expected"]:
            gaps.append(f"path {p['name']!r} has no expect=, so nothing shows it went the way its name says")
        gaps += [f"path {p['name']!r}: {w}" for w in p["wrong"]]
    if crash:
        gaps.insert(0, crash)
    if not t.paths:
        gaps.append("the scenario tried no paths")
    elif not any(p["failed"] for p in t.paths):
        gaps.append("no path ended in an expected error, and errors are where most leaks are")
    for i, c in enumerate(control):
        if isinstance(c, dict):
            if i not in t.lines_at:
                gaps.append(f"the line {c['line']!r} never turned up in {c['place']} on path {c['path']!r}, so a clean result there means nothing")
        elif not any(fits(c, x) for x in t.control_at):
            gaps.append(f"the control value never turned up in {c}, so a clean result there means nothing. "
                        "If a fix took it out of the log, use a fixed log line as control")
    for n in t.track_names:
        if n not in {v.name for v in t.tracked}:
            gaps.append(f"TRACK lists {n}, but no path called t.track for it")
    for host, path in t.unseen.items():
        if host not in app.get("ignore_hosts", {}):
            gaps.append(f"path {path!r}: the app tried to call {host} over https. The call was blocked and its content not seen. "
                        "Point the app at {fake:name} instead")
    entries = merged(sorted(t.findings, key=lambda f: f.level != "leak"))
    if entries:
        print("\nFound")
        show(entries)
    claims = check_claims(t)
    if claims:
        print("\nClaims")
        for answer, claim, detail in claims:
            print(f"  {answer:<11}  {claim}\n               {detail}")
    gaps += [f"claim {claim!r}: {detail}" for answer, claim, detail in claims if answer == "NOT CHECKED"]
    if allow:
        print("\nAllowed by the scenario")
        for r in allow:
            seen = r.get("seen", {})
            print(f"  {', '.join(r['values'])} in {r['place']}: {r['why']}" + ("" if seen or set(r["values"]) <= set(t.track_names) else "  (never seen, drop it or check the path)"))
    print("\nSearched: " + (", ".join(f"{k} ({len(x)})" for k, x in sorted(t.places.items())) or "nothing"))
    print(f"Control found in: {', '.join(sorted(t.control_at)[:8]) or 'nowhere'}")
    for i in sorted(t.lines_at):
        print(f"Log line seen: {control[i]['line']!r} in {control[i]['place']}, path: {control[i]['path']}")
    never = [n for n in t.v if n not in t.sent_all and n != "control"]
    if never:
        print(f"Never sent: {', '.join(never)}")
    for h, why in app.get("ignore_hosts", {}).items():
        if h in t.unseen:
            print(f"Blocked, not seen, ignored: {h} ({why})")
    for n in dict.fromkeys(t.notes):
        print(f"Note: {n}")
    firm = [s for s in static if s[0] == "leak"]
    soft = [s for s in static if s[0] != "leak"]
    if firm:
        print("\nIn the project's files")
        for _, where, what in firm:
            print(f"  LEAK  {where}: {what}")
    if soft:
        print("\nWorth reading in the code (approximate, not counted)")
        for _, where, what in soft[:15]:
            print(f"  {where}: {what}")
        if len(soft) > 15:
            print(f"  and {len(soft) - 15} more. Run leak.py static")
    if gaps:
        print("\nNot checked")
        for g in gaps:
            print(f"  {g}")
    leaks = len([1 for level, _ in entries if level == "leak"]) + len(firm)
    checks = len(entries) + len(firm) - leaks
    broken = len([1 for c in claims if c[0] == "BROKEN"])
    tail = (f"{plural(broken, 'broken claim')}, " if broken else "") + f"{plural(len(t.paths), 'path')}, {plural(len(gaps), 'gap')}, {plural(len(soft), 'line')} of code to read"
    if leaks or checks or broken:
        print(f"\nPROBLEM: {plural(leaks, 'leak')}, {checks} to check, {tail}")
        return 1
    if gaps:
        print(f"\nCOULD NOT CHECK: {tail}")
        return 2
    print(f"\nNOTHING FOUND in these paths: {tail}")
    return 0


# ---------------------------------------------------------------- static pass

LOGS = re.compile(r"(?<![\w.])(?:console\.(?:log|error|warn|info|debug|dir)|(?:self\.|this\.|app\.|Rails\.|request\.|req\.)?_?(?:log|logger|logging|LOG|Log)"
                  r"\.(?:debug|info|warn|warning|error|exception|critical|fatal|log|trace|Print\w*|Info\w*|Error\w*|Debug\w*|Warn\w*)"
                  r"|print|pprint|fmt\.(?:Print|Fprint)\w*|System\.(?:out|err)\.print\w*|error_log|var_dump|print_r|syslog\.syslog)\s*\(")
THROWS = re.compile(r"\b(?:raise\s+[\w.]+|throw\s+new\s+[\w.]+|errors\.New|fmt\.Errorf)\s*\(")
SAFE_CALL = re.compile(r"[\w.]*(?:redact|mask|sanit|scrub|hash|omit|pick|filter|len|bool|count|typeof|type|keys|isset|empty|digest|anonym)\w*\s*\([^()]*\)", re.I)
WHOLE = re.compile(r"\b(?:req|request|ctx\.request|event)\.(body|rawBody|headers|cookies|form|json|data|get_json|params|query|POST|META|values)\b"
                   r"(?:\(\)|\.(?:items|to_dict|decode|entries)\(\))?(?!\s*(?:\[|\??\.|\())", re.I)
OBJECT = re.compile(r"(?<![\w.\"'])(?:\w+\.)*(req|request|user|current_user|currentUser|customer|patient|payload|headers|credentials|session|process\.env|os\.environ)\b"
                    r"(?!\s*(?:\[|\??\.|\(|=[^=]|:|\w))")
NAMED = re.compile(r"(?<![\w])(?:\w+\??\.)*(\w*(?:password|passwd|secret|ssn|card_?number|cvv|cvc|api_?key|access_?token|refresh_?token|auth_?token|private_?key|authorization)|token|jwt)\b"
                   r"(?!\s*(?:\(|=[^=]|:\s*(?:,|\}|$)|\??\.length))", re.I)
RULES = [
    (re.compile(r"\bapp\.run\([^)]*\bdebug\s*=\s*True"), "debug server. Its error pages show code and values", None),
    (re.compile(r"^\s*DEBUG\s*=\s*True\b"), "DEBUG is on. Error pages show settings and local values", r"settings|config|prod"),
    (re.compile(r"\bFLASK_DEBUG\s*[=:]\s*[\"']?(?:1|true)|\bAPP_DEBUG\s*[=:]\s*[\"']?true|\bNODE_ENV\s*[=:]\s*[\"']?development", re.I),
     "debug mode in a deployment file", r"Dockerfile|prod|deploy|\.ya?ml$|\.toml$|Procfile"),
    (re.compile(r"consider_all_requests_local\s*=\s*true"), "full error pages in production", r"production"),
    (re.compile(r"display_errors\s*=\s*(?:On|1)|ini_set\(\s*['\"]display_errors['\"]\s*,\s*['\"]?1"), "PHP errors are shown to visitors", None),
    (re.compile(r"send_?default_?pii[\"']?\s*[=:]\s*true", re.I), "error tracker is told to send personal data", None),
    (re.compile(r"\bcreate_(?:async_)?engine\([^)]*\becho\s*=\s*True"), "SQL echo logs the values in each query", None),
    (re.compile(r"productionBrowserSourceMaps\s*:\s*true"), "source maps are published with the site", None),
    (re.compile(r"(?:\.send|\.json|\.end|\.write|jsonify|HttpResponse|HTMLResponse|JSONResponse)\s*\(.*(?:\b\w*(?:err|error|ex|e)\.stack\b|format_exc\(\))"),
     "sends the stack trace to the caller", None),
]


def call_args(text, start):
    """The text inside a call's brackets, up to 800 characters."""
    depth, i, quote_ = 1, start, None
    while i < min(len(text), start + 800):
        c = text[i]
        if quote_:
            if c == "\\":
                i += 1
            elif c == quote_:
                quote_ = None
        elif c in "\"'`":
            quote_ = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if not depth:
                break
        i += 1
    return text[start:i]


def names_only(s, ext):
    """Drop string text, keep the expressions inside templates and the keys of objects."""
    def one(m):
        raw = m.group()
        body = raw[1:-1]
        if raw[0] == "`":
            return " , " + " , ".join(re.findall(r"\$\{([^}]*)\}", body)) + " , "
        if ext == ".py" and re.search(r"(?<!\w)[rR]?[fF][rR]?$", s[max(0, m.start() - 3):m.start()]):
            return " , " + " , ".join(re.findall(r"\{([^{}!:]*)", body)) + " , "
        if ext == ".rb" and raw[0] == '"':
            return " , " + " , ".join(re.findall(r"#\{([^}]*)\}", body)) + " , "
        return " , "
    return SAFE_CALL.sub(" , ", STRING.sub(one, s))


def static_scan(root, skip=None):
    """[(level, place, what)]. 'leak' only for real-looking secrets and committed .env files."""
    out = []
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, timeout=30)
        tracked = set(r.stdout.decode("utf-8", "replace").split("\0")) - {""} if not r.returncode else None
    except (OSError, subprocess.TimeoutExpired):
        tracked = None
    for p in walk(root):
        rel = p.relative_to(root).as_posix()
        if p == skip or not (tracked is None or rel in tracked or set(p.relative_to(root).parts[:-1]) & BUILD):
            continue
        in_git = tracked is not None and rel in tracked
        if re.match(r"\.env(\.|$)", p.name):
            if in_git and not ENV_SAMPLE.search(p.name) and not re.search(r"\.(test|development|defaults?)$", p.name):
                out.append(("leak", rel, "an .env file is committed to git (not opened)"))
            continue
        size = p.stat().st_size
        if in_git and re.search(r"\.(log|sqlite3?|db|dump|bak)$", p.name) and size and not is_test(rel):
            out.append(("check", rel, "a log, database or backup is committed to git"))
        if size > (20_000_000 if p.suffix == ".map" else 2_000_000):
            continue
        with contextlib.suppress(OSError):
            b = p.read_bytes()
            if b"\0" in b[:4000]:
                continue
            text = decode(b)
            for n, what, level in real_secrets(text):
                soft = is_test(rel) or p.suffix in (".md", ".rst")
                out.append(("check" if soft else level, f"{rel}:{n}", f"real-looking {what}, value not shown"))
            if is_test(rel) or ".min." in p.name or p.suffix in (".md", ".rst", ".txt", ".map"):
                continue
            built = bool(set(p.relative_to(root).parts[:-1]) & (BUILD - {"build"}))
            for n, line in enumerate(text.split("\n"), 1):
                if len(line) > 1000 or re.match(r"\s*(#|//|\*)", line) or built:
                    continue
                for rx, what, only in RULES:
                    if (not only or re.search(only, rel)) and rx.search(line):
                        out.append(("check", f"{rel}:{n}", what))
            if p.suffix in SOURCE and not built:
                out += [("check", f"{rel}:{n}", what) for n, what in read_calls(text, p.suffix)]
    return list(dict.fromkeys(out))


ASSIGN = re.compile(r"^[ \t]*(?:const |let |var )?(\w+)(?:\s*:\s*[\w.]+)?\s*:?=(?!=)\s*(.+)$", re.M)
BODY = re.compile(r"\brfile\.read\(|\b(?:req|request|c|ctx)\.(?:json|text|body|formData)\(\)|\brequest\.get_json\(|io\.ReadAll\(\w+\.Body|php://input")


CARRY = r"(?:loads|load|parse|parse_qsl?|decode|dict|dumps|stringify|fromEntries|URLSearchParams|toString|concat|Unmarshal|items|entries|str|String)"
MAKES = re.compile(r"^[ \t]*(?:export )?(?:async )?(?:def|function|const|let)\s+(\w+)\b[^\n]*(?:\(|=>)[^\n]*[:{]\s*$", re.M)
URL = re.compile(r"\b(?:req|request|ctx|self|this)\.(?:url|originalUrl|path|requestline|full_path|get_full_path\(\)|build_absolute_uri\(\))(?!\w|\s*(?:\.|\[|\())")
MORGAN = re.compile(r"\bmorgan\(\s*['\"`](?:combined|common|dev|short|tiny|[^'\"`]*:url)")
LOGLINE = re.compile(r"^([ \t]*)def log_(?:message|request)\(self,?([^)]*)\):[^\n]*\n((?:\1[ \t]+[^\n]*\n?|[ \t]*\n)+)", re.M)
STORE = re.compile(r"\.(?:execute|executemany|query|run|exec|insert\w*|create\w*|save|set|setex|add|put\w*|rpush|lpush|publish|enqueue|send_task)\s*\(", re.I)


def body_names(text):
    """Local names that hold a whole request body or form, followed through json.loads and the like."""
    names, makers = set(), set()
    marks = list(MAKES.finditer(text))
    for m, after in zip(marks, marks[1:] + [None]):
        part = text[m.end():after.start() if after else len(text)]
        if any(BODY.search(r) or WHOLE.search(r) for r in re.findall(r"\breturn\b([^\n]*)", part)):
            makers.add(m.group(1))
    if re.search(r"\.on\(\s*['\"]data['\"]|\bof\s+req\b", text):
        grown = set(re.findall(r"\b(\w+)\s*\+=\s*\w+", text)) | set(re.findall(r"\b(\w+)\.push\(\s*\w+\s*\)", text))
        names |= {n for n in grown if re.search(rf"\b{n}\s*=\s*(?:''|\"\"|``|\[\])", text)}
    for _ in range(4):
        for m in ASSIGN.finditer(text):
            right = m.group(2)
            if BODY.search(right) or WHOLE.fullmatch(re.sub(r"^await ", "", right.strip(" ;"))) or \
                    any(re.search(rf"\b{f}\(", right) for f in makers) or \
                    any(re.search(rf"\b{CARRY}\(\s*{n}\b\s*[,).]", right) or re.fullmatch(rf"{n}\.(?:decode|toString|strip|trim)\([^)]*\)", right.strip(" ;")) for n in names):
                names.add(m.group(1))
    return names


def read_calls(text, ext):
    out = []
    names = body_names(text)
    any_name = "|".join(sorted(names)) or r"(?!)"
    held = re.compile(rf"(?<![\w.])(?:{any_name})\b(?:\.(?:decode|toString|strip|trim|copy|items|entries)\(|(?!\s*(?:\[|\??\.|\(|=[^=]|:)))")
    packed = re.compile(rf"\b(?:json\.dumps|dumps|JSON\.stringify|pickle\.dumps)\s*\((?:.*?[\s,:({{\[*.])??(?:{any_name}|req\.body|request\.(?:json|form|data|POST))\b(?!\s*(?:\[|\??\.|:))", re.S)
    blobs = {m.group(1) for m in ASSIGN.finditer(text) if packed.search(m.group(2))}
    axios = re.search(r"\baxios\b", text)
    skip = lambda at: re.match(r"\s*(#|//|\*)", text[text.rfind("\n", 0, at) + 1:at + 1]) or re.search(r"\b(?:def|func|function)\s+$", text[text.rfind("\n", 0, at) + 1:at])
    line = lambda at: text.count("\n", 0, at) + 1
    for rx, verb in ((LOGS, "logs"), (THROWS, "puts in an error message")):
        for m in rx.finditer(text):
            if skip(m.start()):
                continue
            args = names_only(call_args(text, m.end()), ext)
            hit = WHOLE.search(args) or OBJECT.search(args) or NAMED.search(args) or held.search(args)
            n = line(m.start())
            if hit:
                what = re.sub(r"\s+|\.\w+\($" if hit.re is held else r"\s+", "", hit.group())
                if hit.re is NAMED:
                    out.append((n, f"{verb} {what}"))
                elif verb == "logs":
                    out.append((n, f"logs the whole {what}" + (", which holds a request body" if hit.re is held else "")))
            elif verb == "logs" and URL.search(args):
                out.append((n, "logs the full address, with any token or email in it"))
            elif axios and verb == "logs" and re.search(r"(?<![\w.])(?:err|error|e|ex)\b(?!\s*\??\.|\w)", args):
                out.append((n, "logs a whole axios error, which carries request headers and body"))
    for m in STORE.finditer(text):
        if skip(m.start()):
            continue
        args = call_args(text, m.end())
        if packed.search(args) or blobs and re.search(rf"(?<![\w.])(?:{'|'.join(sorted(blobs))})\b(?!\s*[.\[(=])", names_only(args, ext)):
            out.append((line(m.start()), "stores a whole form or request body as one text"))
    for m in LOGLINE.finditer(text):
        writes = LOGS.search(m.group(3)) or re.search(r"\.write\(|super\(\)", m.group(3))
        if writes and re.search(r"\bargs\b|\bself\.(?:path|requestline)\b", m.group(3)):
            out.append((line(m.start()), "writes a log line for every request, with any token or email in the address"))
    for m in MORGAN.finditer(text):
        if not skip(m.start()):
            out.append((line(m.start()), "request log keeps the full address, with any token or email in it"))
    return sorted(set(out))


def static(a):
    root = Path(a.folder or ".").resolve()
    if not root.is_dir():
        raise Stop(f"no such folder: {a.folder}")
    read = [p for p in walk(root) if p.suffix in SOURCE]
    if not read:
        raise Stop("no source files this can read")
    found = static_scan(root)
    for level, where, what in sorted(found, key=lambda x: x[0] != "leak"):
        print(f"{'LEAK' if level == 'leak' else 'check this'}  {where}: {what}")
    print(f"{'' if not found else chr(10)}{plural(len(found), 'line')} to look at in {plural(len(read), 'source file')}. "
          "Approximate: it reads text, not meaning." + ("" if found else " Zero proves nothing.") + " Only a run shows what is really written.")
    return 1 if found else 0


TEMPLATE = '''# {port}, {closed_port}, {dir}, {fake:NAME} and {value:NAME} are filled in for you.
APP = {
    "start": "python app.py",
    "env": {"PORT": "{port}", "DATABASE_URL": "sqlite:///dev.db", "MAIL_URL": "{fake:mail}", "MAIL_KEY": "{value:token}"},
}

# Where the control value must turn up. Pick places the app really writes to.
CONTROL_IN = ["stderr:app", "db:orders.note"]

# Secrets the app makes itself. Register each with t.track when a path gets one.
TRACK = ["session"]

# Every other place is a finding. Name places exactly; * matches anything.
ALLOW = [
    {"values": "name email", "place": "db:users.*", "why": "account data, needed to run the service"},
    {"values": "email", "place": "response:GET /me 200", "why": "your own profile"},
    {"values": "email", "place": "outgoing:mail POST /send", "why": "the receipt goes to them"},
    {"values": "token", "place": "outgoing:mail POST /send", "why": "our key for that service"},
]

# One entry per sentence of the privacy statement. Leave it out if there is none.
CLAIMS = [
    {"claim": "We never store card numbers", "values": "card", "never_in": ["db:*", "file:*"]},
    {"claim": "We delete accounts after 30 days", "ask": "needs the clean-up job and a person"},
]


def scenario(t):
    user = {"email": t.email, "password": t.password, "name": t.name}

    with t.path("sign up and order"):
        t.request("POST", "/signup", json=user, expect="ok")
        r = t.request("POST", "/login", json=user, expect=200)
        t.track("session", r.json()["token"])      # or t.cookies["sid"], or a link in t.fakes["mail"].calls[-1]["body"]
        t.request("GET", "/me", expect=200)
        t.request("POST", "/orders", json={"note": t.control, "card": t.card}, expect="ok")

    with t.path("bad input"):
        t.request("POST", "/signup", json={**user, "phone": [t.phone]}, expect="error")
        t.request("POST", "/signup", body='{"password": "' + t.token + '", broken', expect="error")

    with t.path("mail service hangs", fresh=True):
        t.fakes["mail"].hang()
        t.request("POST", "/signup", json=user, expect="error")

    with t.path("database down", env={"DATABASE_URL": "postgres://127.0.0.1:{closed_port}/none"}):
        t.request("POST", "/signup", json=user, expect="error")
'''


def forms(a):
    values = make_values({"yours": a.value} if a.value else {})
    self_test(values)
    use = [values["yours"]] if a.value else list(values.values())
    text = sys.stdin.read() if a.text == "-" else a.text
    hits = search(text, use)
    for n, name, form, _ in hits:
        print(f"line {n}: {'found' if a.value else name}, {form}")
    print(f"{plural(len(hits), 'hit')}")
    return 1 if hits else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("template", help="print a scenario to fill in")
    p = sub.add_parser("run", help="run a scenario and search everything the app produced")
    p.add_argument("scenario")
    p.add_argument("--root", help="project folder (default: the current one)")
    p.add_argument("--timeout", type=int, default=300, help="seconds for the whole run (default 300)")
    Safety.options(p)
    p.add_argument("--keep", action="store_true", help="keep the temporary copy and its output, to look at by hand")
    p = sub.add_parser("static", help="read the code for risky logging and debug settings")
    p.add_argument("folder", nargs="?")
    p = sub.add_parser("forms", help="try the search on a piece of text")
    p.add_argument("text", help="the text, or - for standard input")
    p.add_argument("--value", required=True, help="a made-up value to look for, never a real one")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "template":
            print(TEMPLATE, end="")
            return 0
        return {"run": run, "static": static, "forms": forms}[a.cmd](a)
    except Stop as e:
        print(f"COULD NOT CHECK: {e}")
        return 2
    except KeyboardInterrupt:
        print("COULD NOT CHECK: stopped")
        return 2
    except Exception as e:                            # a crash here must not look like "problem found"
        at = traceback.extract_tb(e.__traceback__)[-1]
        print(f"COULD NOT CHECK: this script failed at line {at.lineno}: {type(e).__name__}: {hide(str(e))[:200]}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
