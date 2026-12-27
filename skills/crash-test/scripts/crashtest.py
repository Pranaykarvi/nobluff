#!/usr/bin/env python3
"""Stop an operation at every step, retry it, and check that nothing was lost, doubled or half done.

  crashtest.py template > .nobluff/crash_pay.py    print a scenario to fill in
  crashtest.py run .nobluff/crash_pay.py           Python: stop at every step
  crashtest.py cmd --run CMD --check CMD           any language: kill at many moments

Python code runs in a temporary copy of the current folder. Standard library only.
Exit 0: every rule held at every point tried. 1: something to fix or check. 2: could not check."""
import argparse
import ast
import asyncio
import atexit
import builtins
import contextvars
import errno
import fnmatch
import functools
import gc
import hashlib
import inspect
import io
import json
import linecache
import os
import re
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import weakref
from pathlib import Path
from urllib.parse import unquote

SKIP = {".git", ".nobluff", "__pycache__", ".pytest_cache", ".mypy_cache", "node_modules"}
ME = os.path.abspath(__file__)
STDLIB = os.path.dirname(os.path.abspath(os.__file__))

TEMPLATE = '''"""Crash scenario: a customer pays for an order."""
import sqlite3
from shop import pay                      # your code

# IGNORE = ["*.log"]                      # files whose writes are not worth a crash point


def wire(w):
    """Runs in every process before your code. Swap real services for fakes here."""
    pay.charge = w.fake("bank")           # records each call on disk, so it outlives a crash
    # w.fake("bank", reply="ch_1")                 what the real call returns. The default is {"id": "bank-1", "ok": True}
    # w.fake("bank", reply=lambda n, **k: f"ch_{n}")   a new answer for each call
    # w.fake("bank", key="idempotency_key")        only if the real service honours that argument
    # w.fake("bank", key=2)                        the same, when it is passed third by position
    # w.fake("bank", key="ref", like=bank.charge)  or read its position from the real function
    # w.fake("bank", error=[requests.Timeout, requests.ConnectionError])   what your real client raises
    # w.external("queue.push", my_fake_function)   a fake you wrote; keep its state in w.ledger("queue")


def setup(w):
    """Fresh state. w.dir is an empty folder and the current folder."""
    db = sqlite3.connect("app.db")
    db.execute("CREATE TABLE payments (order_id TEXT, amount INTEGER)")
    db.commit()


def operation(w):
    pay.pay_order("app.db", "order-1", 500)
    # If the service is passed in as an argument, build a small object from fakes:
    #   bank = types.SimpleNamespace(transfer=w.fake("bank.transfer", key="ref"))
    #   pay.pay_order("app.db", "order-1", 500, bank)


# def retry(w): ...                       # only if a retry differs from calling operation again


def rule_charged_once(w):
    """the customer is charged exactly once"""
    calls = w.ledger("bank").all()
    assert len(calls) == 1, f"{len(calls)} charges"


def rule_payment_saved(w):
    """the payment is saved exactly once"""
    n = sqlite3.connect("app.db").execute("SELECT count(*) FROM payments").fetchone()[0]
    assert n == 1, f"{n} rows"


# def always_readable(w):                 # always_ rules must also hold right after the crash,
#     """orders.json is never half written"""          # before any retry
#     json.load(open("orders.json"))


# More operations in the same file: one class each. The functions above are shared by all of them.
# class Refund:
#     def setup(self, w): ...              # runs after the shared setup
#     def operation(self, w): ...
#     def rule_refunded_once(self, w): ...
'''


class Cannot(Exception):
    """The check cannot be done; exit 2."""


class Refused(BaseException):
    """Something real would be touched. BaseException, so the code under test can't swallow it."""


# ---------------------------------------------------------------- inside the child process

quiet = contextvars.ContextVar("quiet", default=False)


class Hush:
    def __enter__(self):
        self.token = quiet.set(True)

    def __exit__(self, *a):
        quiet.reset(self.token)


class Tracker:
    """Numbers each outside effect and, when told to, stops the process at one of them."""

    def __init__(self, box, project, scenario, plan, opts, messages):
        self.box, self.project, self.scenario, self.plan, self.opts = box, project, scenario, plan, opts
        self.ignore, self.armed, self.n = [], False, 0
        self.lock = threading.Lock()
        self.unsynced, self.streams, self.fds = {}, weakref.WeakSet(), {}
        self.out = os.open(messages, os.O_WRONLY | os.O_CREAT | os.O_APPEND)

    def send(self, **m):
        os.write(self.out, (json.dumps(m, default=str) + "\n").encode())

    def site(self):
        f, fallback, last = sys._getframe(1), None, None
        while f:
            name = f.f_code.co_filename
            if name != ME and not name.startswith("<"):
                full = os.path.abspath(name)
                rel = os.path.relpath(full, self.project)
                if full == self.scenario:
                    fallback = fallback or f"{os.path.basename(name)}:{f.f_lineno}"
                elif not rel.startswith("..") and rel.split(os.sep)[0] != "node_modules" and "site-packages" not in rel:
                    return f"{rel}:{f.f_lineno}"
                elif not full.startswith(STDLIB):
                    last = last or f"{full}:{f.f_lineno}"
            f = f.f_back
        return fallback or last or "unknown place"

    def step(self, kind, label, do, half=None, before=None, after=None):
        if not self.armed or quiet.get():
            with Hush():
                return do()
        site = self.site()
        with self.lock:
            self.n += 1
            me = self.n
        plan = self.plan
        choices = {"before": kinds_of(before), "after": kinds_of(after)}
        if plan and plan["n"] == me:
            if [kind, site] != plan["is"]:
                self.send(t="drift", kind=kind, site=site)
                os._exit(3)
            how, when, *which = plan["how"].split(" ", 2)
            self.send(t="hit")
            with Hush():
                if when == "halfway":
                    half()
                elif when == "after":
                    do()
            if how == "kill":
                os.kill(os.getpid(), signal.SIGKILL)
                time.sleep(60)
            options = choices["after" if when == "after" else "before"]
            raise options[which[0] if which else next(iter(options))]()
        if not plan:
            points = ["kill before"] + ["kill halfway"] * bool(half) + ["kill after"]
            for when, options in choices.items():
                when = "halfway" if half else when
                points += [f"error {when} {name}" if len(options) > 1 else f"error {when}" for name in options]
            self.send(t="step", n=me, kind=kind, label=label, site=site, points=points)
        try:
            with Hush():
                return do()
        except BaseException:
            if not plan:
                self.send(t="void", n=me)
            raise

    def full(self, path, dir_fd=None):
        path = os.fsdecode(path)
        if dir_fd is not None and not os.path.isabs(path):
            path = os.path.join(self.fd_path(dir_fd) or os.getcwd(), path)
        head, tail = os.path.split(os.path.abspath(path))
        return os.path.join(os.path.realpath(head), tail)

    def fd_path(self, fd):
        if os.path.exists(f"/proc/self/fd/{fd}"):
            return os.path.realpath(f"/proc/self/fd/{fd}")
        try:
            import fcntl
            return os.fsdecode(fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH", 50), b"\0" * 1024).rstrip(b"\0"))
        except (ImportError, OSError, ValueError):
            return self.fds.get(fd)

    def show(self, path):
        rel = os.path.relpath(path, os.path.join(self.box, "state"))
        return os.path.relpath(path, self.box) if rel.startswith("..") else rel

    def guard(self, path, what):
        real = os.path.realpath(path)
        for p in (path, real):
            if p != self.box and not p.startswith(self.box + os.sep):
                self.refuse(f"{what} {p}", "It is outside the test folder, so it was not touched. Point the code at w.dir")

    def refuse(self, what, why):
        self.send(t="refused", what=what, why=why, site=self.site())
        raise Refused(what)

    def ignored(self, path):
        rel = self.show(path)
        return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(os.path.basename(rel), g) for g in self.ignore)


def kinds_of(errors):
    """Name each way a call can fail, so every one gets its own point."""
    if not errors:
        return {}
    if callable(errors):
        return {"error": errors}
    return {type(e()).__name__: e for e in errors}


BROAD = (sqlite3.Error, ValueError, LookupError, TypeError, AttributeError, ArithmeticError, AssertionError, ImportError, FileNotFoundError,
         FileExistsError, PermissionError, StopIteration, StopAsyncIteration, KeyboardInterrupt, SystemExit)


def uncaught_kinds(T, name, errors):
    """Error types the code catches around this call that the fake never raises."""
    f = sys._getframe(2)
    while f:
        path, line = f.f_code.co_filename, f.f_lineno
        if os.path.abspath(path).startswith(T.project + os.sep) and "site-packages" not in path:
            try:
                tree = ast.parse("".join(linecache.getlines(path)))
            except SyntaxError:
                tree = ast.Module([], [])
            for node in ast.walk(tree):
                if not isinstance(node, ast.Try) or not node.body or not node.body[0].lineno <= line <= node.body[-1].end_lineno:
                    continue
                for h in node.handlers:
                    for t in h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]:
                        kind = lookup(t, f)
                        if isinstance(kind, type) and issubclass(kind, BaseException) and kind not in (Exception, BaseException, OSError) \
                                and not issubclass(kind, BROAD) and not any(isinstance(e(), kind) for e in errors):
                            T.send(t="uncaught", call=name, kind=ast.unparse(t) if hasattr(ast, "unparse") else kind.__name__,
                                   site=f"{os.path.relpath(path, T.project)}:{h.lineno}")
        f = f.f_back


def lookup(node, frame):
    if isinstance(node, ast.Name):
        for space in (frame.f_locals, frame.f_globals, vars(builtins)):
            if node.id in space:
                return space[node.id]
    if isinstance(node, ast.Attribute):
        return getattr(lookup(node.value, frame), node.attr, None)
    return None


def regular(path):
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return True


def os_error(code, path=None):
    return lambda: OSError(code, os.strerror(code), path)


def install(T):
    real = {n: getattr(os, n) for n in ("open", "write", "fsync", "fdatasync", "rename", "replace", "unlink", "remove", "rmdir", "mkdir",
                                        "link", "symlink", "truncate", "ftruncate", "sendfile", "copy_file_range", "system") if hasattr(os, n)}
    real_open = io.open
    patched = {}

    class Raw(io.FileIO):
        """The bottom layer of a file, where bytes really reach the system."""
        broken = False

        def write(self, b):
            if not self.where:
                return super().write(b)
            if self.broken:
                raise os_error(errno.ENOSPC, self.where)()
            data = bytes(b)
            if not data:
                return 0
            T.unsynced[self.where] = True

            def full():
                self.broken = True
                return os_error(errno.ENOSPC, self.where)()
            half = (lambda: super(Raw, self).write(data[:len(data) // 2])) if len(data) > 1 else None
            return T.step("write", f"write {T.show(self.where)}", lambda: super(Raw, self).write(data), half, full)

        def truncate(self, size=None):
            if not self.where:
                return super().truncate(size)
            return T.step("truncate", f"truncate {T.show(self.where)}", lambda: super(Raw, self).truncate(size), None, os_error(errno.EIO, self.where))

    def fake_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None):
        plain = lambda: real_open(file, mode, buffering, encoding, errors, newline, closefd, opener)
        if not isinstance(mode, str) or not set(mode) & set("wax+"):
            return plain()
        by_fd = isinstance(file, int)
        path = T.fd_path(file) if by_fd else T.full(file)
        if by_fd and not stat.S_ISREG(os.fstat(file).st_mode) or not path or not opener and not regular(path):
            return plain()
        if not opener and not by_fd:
            T.guard(path, "write to")
        if quiet.get() or T.ignored(path):
            with Hush():
                return plain()
        binary, bare = "b" in mode, mode.replace("b", "").replace("t", "")
        if binary and (encoding is not None or errors is not None or newline is not None) or binary and "t" in mode or not binary and buffering == 0:
            return plain()
        make = lambda: Raw(file, bare, closefd, opener)
        if by_fd or opener or not ("w" in bare or not os.path.exists(path)) or "r" in bare:
            raw = make()
        else:
            verb = "empty" if os.path.exists(path) else "create"
            raw = T.step("open", f"{verb} {T.show(path)}", make, None, os_error(errno.ENOSPC, path))
        raw.where = path if not opener else T.fd_path(raw.fileno())
        if raw.where and T.ignored(raw.where):
            raw.where = None
        if buffering == 0:
            return raw
        size = buffering if buffering > 1 else max(getattr(raw, "_blksize", 0), io.DEFAULT_BUFFER_SIZE)
        kind = io.BufferedRandom if "+" in bare else io.BufferedWriter
        f = kind(raw, size)
        if not binary:
            f = io.TextIOWrapper(f, encoding, errors, newline, buffering == 1)
            f.mode = mode
        T.streams.add(f)
        return f

    def os_open(path, flags, mode=0o777, *, dir_fd=None):
        go = lambda: real["open"](path, flags, mode, dir_fd=dir_fd)
        if not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            return go()
        full = T.full(path, dir_fd)
        if not regular(full):
            return go()
        T.guard(full, "write to")
        there = os.path.exists(full)
        if T.ignored(full) or there and not flags & os.O_TRUNC or not there and not flags & os.O_CREAT:
            with Hush():
                fd = go()
        else:
            fd = T.step("open", f"{'empty' if there else 'create'} {T.show(full)}", go, None, os_error(errno.ENOSPC, full))
        T.fds[fd] = full
        return fd

    def fd_step(name, verb, code, half=False):
        def f(fd, *a, **k):
            go = lambda: real[name](fd, *a, **k)
            n = fd if isinstance(fd, int) else fd.fileno()
            path = T.fd_path(n) if stat.S_ISREG(os.fstat(n).st_mode) else None
            if not path or not path.startswith(T.box) or T.ignored(path):
                return go()
            if "sync" in name:
                T.unsynced.pop(path, None)
            else:
                T.unsynced[path] = True
            part = (lambda: real[name](fd, bytes(a[0])[:len(bytes(a[0])) // 2])) if half and len(bytes(a[0])) > 1 else None
            return T.step(verb, f"{verb} {T.show(path)}", go, part, os_error(code, path))
        return f

    def path_step(name, verb, code):
        def f(path, *a, **k):
            go = lambda: real[name](path, *a, **k)
            if isinstance(path, int):
                return go()
            full = T.full(path, k.get("dir_fd"))
            if name == "mkdir" and os.path.isdir(full) or name in ("unlink", "remove", "rmdir") and not os.path.lexists(full):
                return go()
            T.guard(os.path.dirname(full) if os.path.islink(full) else full, verb)
            if T.ignored(full):
                return go()
            return T.step(verb, f"{verb} {T.show(full)}", go, None, os_error(code, full))
        return f

    def pair_step(name, verb):
        def f(src, dst, *a, **k):
            go = lambda: real[name](src, dst, *a, **k)
            to = T.full(dst, k.get("dst_dir_fd", k.get("dir_fd")))
            T.guard(os.path.dirname(to), verb + " to")
            if name == "symlink":
                return T.step(verb, f"{verb} {T.show(to)}", go, None, os_error(errno.EIO, to))
            frm = T.full(src, k.get("src_dir_fd"))
            if verb == "rename":
                T.guard(os.path.dirname(frm), "rename")
            if T.armed and not quiet.get() and T.unsynced.pop(frm, None) and verb == "rename":
                T.send(t="unsynced", site=T.site(), path=T.show(to))
            if T.ignored(to):
                return go()
            return T.step(verb, f"{verb} {T.show(frm)} to {T.show(to)}", go, None, os_error(errno.EIO, to))
        return f

    def out_fd(name):
        def f(a, b, *rest, **k):
            fd = a if name == "sendfile" else b
            path = T.fd_path(fd) if stat.S_ISREG(os.fstat(fd).st_mode) else None
            go = lambda: real[name](a, b, *rest, **k)
            return T.step("write", f"write {T.show(path)}", go, None, os_error(errno.ENOSPC, path)) if path else go()
        return f

    patched["open"] = os_open
    patched["write"] = fd_step("write", "write", errno.ENOSPC, True)
    patched["ftruncate"] = fd_step("ftruncate", "truncate", errno.EIO)
    for n in ("fsync", "fdatasync"):
        patched[n] = fd_step(n, "fsync", errno.EIO)
    for n in ("unlink", "remove"):
        patched[n] = path_step(n, "delete", errno.EACCES)
    patched["rmdir"] = path_step("rmdir", "remove folder", errno.EACCES)
    patched["mkdir"] = path_step("mkdir", "make folder", errno.ENOSPC)
    patched["truncate"] = path_step("truncate", "truncate", errno.EIO)
    for n, verb in (("rename", "rename"), ("replace", "rename"), ("link", "link"), ("symlink", "symlink")):
        patched[n] = pair_step(n, verb)
    for n in ("sendfile", "copy_file_range"):
        patched[n] = out_fd(n)
    patched["system"] = lambda command: T.step("run", f"run {short(command)}", lambda: real["system"](command))
    for n in real:
        patched[n] = functools.wraps(real[n])(patched[n])
        setattr(os, n, patched[n])
    builtins.open = io.open = functools.wraps(real_open)(fake_open)
    for s in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
        s.update({patched[n] for n in real if real[n] in s})
    for n in ("_USE_CP_SENDFILE", "_USE_CP_COPY_FILE_RANGE", "_HAS_FCOPYFILE"):
        if hasattr(shutil, n):
            setattr(shutil, n, False)
    # Python 3.8 to 3.10 pathlib keeps its own references to these functions.
    accessor = getattr(sys.modules.get("pathlib"), "_NormalAccessor", None)
    for n, v in list(vars(accessor).items()) if accessor else []:
        v = getattr(v, "__func__", v)
        for o in real:
            if v is real[o]:
                setattr(accessor, n, staticmethod(patched[o]))
        if v is real_open:
            setattr(accessor, n, staticmethod(io.open))
    sys.modules.pop("tempfile", None)
    install_sql(T)
    install_run(T)

    def audit(event, args):
        if event in ("socket.connect", "socket.sendto") and not T.opts.allow_network:
            address = args[1]
            if isinstance(address, tuple):
                T.refuse(f"connect to {address[0]}:{address[1]}", "A real service must not be called over and over. Replace it with w.fake(...) in wire(w)")
        elif event == "socket.getaddrinfo" and not T.opts.allow_network and args[0] not in (None, "", "localhost", "127.0.0.1", "::1"):
            T.refuse(f"look up {args[0]}", "A real service must not be called over and over. Replace it with w.fake(...) in wire(w)")
        elif event == "open" and T.armed and not quiet.get() and isinstance(args[0], (str, bytes)) and isinstance(args[2], int):
            if args[2] & (os.O_WRONLY | os.O_RDWR):
                path = T.full(args[0])
                if regular(path) and not T.ignored(path):
                    T.guard(path, "write to")
                    T.send(t="unseen", what=f"write to {T.show(path)}", site=T.site())
    sys.addaudithook(audit)

    def forked():
        T.armed = False
        T.send(t="unseen", what="a forked worker process", site="")
    os.register_at_fork(after_in_child=lambda: T.armed and forked())


COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
READS = {"SELECT", "PRAGMA", "EXPLAIN", "BEGIN", "SAVEPOINT", "VALUES", "ATTACH", "DETACH", "ROLLBACK", "ANALYZE", ""}


def short(s, n=60):
    if isinstance(s, (list, tuple)):
        s = " ".join(os.fsdecode(x) for x in s)
    s = " ".join(str(os.fsdecode(s) if isinstance(s, (bytes, os.PathLike)) else s).split())
    return s if len(s) <= n else s[:n - 3] + "..."


def install_sql(T):
    busy = lambda: sqlite3.OperationalError("database is locked")
    lost = (lambda: sqlite3.OperationalError("connection lost before the reply")) if T.opts.remote_db else None
    classes = {}

    def verb(sql):
        bare = COMMENT.sub(" ", sql).strip().lstrip("; \n\t")
        word = re.match(r"[A-Za-z]*", bare).group().upper()
        if word == "WITH":
            word = "INSERT" if re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", bare, re.I) else "SELECT"
        return word, bare

    class Cur:
        total = None

        @property
        def rowcount(self):
            return super().rowcount if self.total is None else self.total

        def _go(self, sql, do):
            c = self.connection
            if not c.where or not isinstance(sql, str):
                return do()
            word, bare = verb(sql)
            if word in READS or word in ("COMMIT", "END") and not c.in_transaction:
                return do()
            if word in ("COMMIT", "END"):
                return T.step("commit", f"commit {c.where}", do, None, busy, lost)
            return T.step("sql", f"sql {short(bare)}", do, None, busy, lost)

        def execute(self, sql, *a):
            self.total = None
            return self._go(sql, lambda: super(Cur, self).execute(sql, *a))

        def executemany(self, sql, rows):
            c = self.connection
            saved_per_row = c.where and not c.in_transaction and (getattr(c, "autocommit", -1) is True or getattr(c, "autocommit", -1) == -1 and c.isolation_level is None)
            if not saved_per_row or quiet.get() or not T.armed or verb(sql)[0] in READS:
                return self._go(sql, lambda: super(Cur, self).executemany(sql, rows))

            # Each row is saved on its own here, so a crash can land between rows.
            done = 0
            for row in rows:
                self.execute(sql, row)
                done += max(super().rowcount, 0)
            self.total = done
            return self

        def executescript(self, script):
            c = self.connection
            if not c.where or quiet.get() or not T.armed or not isinstance(script, str):
                return super().executescript(script)
            legacy = getattr(c, "autocommit", -1) == -1
            level = c.isolation_level
            if legacy:
                c.commit()
                c.isolation_level = None
            try:
                part = ""
                for piece in re.split(r"(?<=;)", script):
                    part += piece
                    if sqlite3.complete_statement(part) or piece is script:
                        self.execute(part)
                        self.fetchall()
                        part = ""
                if COMMENT.sub(" ", part).strip():
                    self.execute(part)
            finally:
                if legacy and level is not None:
                    c.isolation_level = level
            return self

    class Con:
        where = None

        def cursor(self, factory=sqlite3.Cursor):
            if isinstance(factory, type) and issubclass(factory, sqlite3.Cursor):
                factory = mix(Cur, factory)
            return super().cursor(factory)

        def execute(self, *a):
            return self.cursor().execute(*a)

        def executemany(self, *a):
            return self.cursor().executemany(*a)

        def executescript(self, *a):
            return self.cursor().executescript(*a)

        def commit(self):
            if not self.where or not self.in_transaction:
                return super().commit()
            return T.step("commit", f"commit {self.where}", lambda: super(Con, self).commit(), None, busy, lost)

        def __exit__(self, kind, *a):
            if kind is None:
                try:
                    self.commit()
                except BaseException:
                    self.rollback()
                    raise
            else:
                self.rollback()
            return False

    def mix(top, base):
        if issubclass(base, top):
            return base
        if (top, base) not in classes:
            classes[top, base] = type(base.__name__, (top, base), {})
        return classes[top, base]

    real = sqlite3.connect

    def connect(database, *a, **k):
        a = list(a)
        base = a[4] if len(a) > 4 else k.get("factory", sqlite3.Connection)
        if isinstance(base, type) and issubclass(base, sqlite3.Connection):
            if len(a) > 4:
                a[4] = mix(Con, base)
            else:
                k["factory"] = mix(Con, base)
        name, query = os.fsdecode(database), ""
        if name.startswith("file:"):
            name, _, query = name[5:].partition("?")
            name = unquote(re.sub(r"^//(localhost)?(?=/)", "", name))
        where = None
        if name and name != ":memory:" and "mode=memory" not in query and "mode=ro" not in query and "immutable=1" not in query:
            path = T.full(name)
            T.guard(path, "open database")
            where = None if T.ignored(path) else T.show(path)
        with Hush():
            c = real(database, *a, **k)
        if isinstance(c, Con):
            c.where = where
        return c
    sqlite3.connect = sqlite3.dbapi2.connect = connect


def install_run(T):
    no_start = os_error(errno.EAGAIN)
    RealPopen, real_run, real_call = subprocess.Popen, subprocess.run, subprocess.call

    class Popen(RealPopen):
        def __init__(self, args, *a, **k):
            T.step("run", f"start {short(args)}", lambda: super(Popen, self).__init__(args, *a, **k), None, no_start)

    def whole(real):
        def f(*a, **k):
            args = a[0] if a else k.get("args", "")
            late = (lambda: subprocess.TimeoutExpired(args, k["timeout"])) if k.get("timeout") else None
            return T.step("run", f"run {short(args)}", lambda: real(*a, **k), None, no_start, late)
        return functools.wraps(real)(f)
    subprocess.Popen, subprocess.run, subprocess.call = Popen, whole(real_run), whole(real_call)


class Ledger:
    """An append-only list on disk. It plays the outside world, so it survives a crash."""

    def __init__(self, folder, name):
        self.path = os.path.join(folder, re.sub(r"[^\w.-]", "_", name) + ".jsonl")

    def add(self, item):
        with Hush(), io.open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(item, default=str) + "\n")

    def all(self):
        try:
            with io.open(self.path, encoding="utf-8") as f:
                return [json.loads(x) for x in f]
        except FileNotFoundError:
            return []


class World:
    def __init__(self, T):
        self._T, self.dir = T, Path(T.box, "state")

    def ledger(self, name):
        return Ledger(os.path.join(self._T.box, "outside"), name)

    def external(self, name, fn, error=None):
        """Make each call to fn a crash point. error is what your client raises on a failed call, or a list of them."""
        T = self._T
        T.send(t="made", call=name)

        def build(e):
            return lambda: e() if isinstance(e, type) or not isinstance(e, BaseException) and callable(e) else e
        if error is None:
            # Code often handles a timeout and a dropped connection differently, so both are tried.
            before = [build(ConnectionRefusedError("connection refused")), build(TimeoutError("timed out"))]
            after = [build(TimeoutError("timed out waiting for the reply")), build(ConnectionResetError("connection dropped before the reply"))]
        else:
            before = after = [build(e) for e in (error if isinstance(error, (list, tuple)) else [error])]

        def begin():
            if T.armed and not T.plan and not quiet.get():
                T.send(t="called", call=name)
                uncaught_kinds(T, name, before + after)
        if inspect.iscoroutinefunction(fn):
            async def call(*a, **k):
                def do():
                    # The fake runs to its end in one go, on its own loop, so the step stays whole.
                    box = []
                    t = threading.Thread(target=lambda: box.append(guarded(lambda: asyncio.run(fn(*a, **k)))))
                    t.start()
                    t.join()
                    ok, value = box[0]
                    if not ok:
                        raise value
                    return value
                begin()
                return T.step("call", f"call {name}", do, None, before, after)
        else:
            def call(*a, **k):
                begin()
                return T.step("call", f"call {name}", lambda: fn(*a, **k), None, before, after)
        call.__name__ = call.__qualname__ = re.sub(r"\W", "_", name)
        return call

    def fake(self, name, key=None, reply=None, error=None, like=None):
        """A stand-in service that records each call in w.ledger(name).

        reply is what the real service answers: a value, or a function that gets the call's number and then
        its arguments. Without it, the answer is {"id": "NAME-1", "ok": True}.
        With key, a repeated key is not acted on again. key is an argument name, a position counted from 0,
        or a function of the call. like is the real function: its signature names the positional arguments."""
        T, book, keys = self._T, self.ledger(name), self.ledger("." + name)
        shape = inspect.signature(like) if like else None
        if shape and list(shape.parameters)[:1] == ["self"]:
            shape = shape.replace(parameters=list(shape.parameters.values())[1:])
        if isinstance(key, str) and shape and key not in shape.parameters and not any(p.kind is p.VAR_KEYWORD for p in shape.parameters.values()):
            raise Cannot(f"{name}: the real function has no argument called {key}")

        def serve(*a, **k):
            named, rest = dict(k), list(a)
            if shape:
                named, rest = {}, []
                for n, v in shape.bind(*a, **k).arguments.items():
                    kind = shape.parameters[n].kind
                    if kind is inspect.Parameter.VAR_KEYWORD:
                        named.update(v)
                    elif kind is inspect.Parameter.VAR_POSITIONAL:
                        rest += v
                    else:
                        named[n] = v
            item = json.loads(json.dumps(dict(named, args=rest), default=str))
            n = len(book.all()) + 1
            if key is not None:
                if callable(key):
                    value = key(*a, **k)
                elif isinstance(key, int):
                    value = a[key] if -len(a) <= key < len(a) else None
                else:
                    value = item.get(key)
                if T.armed and not T.plan:
                    T.send(t="nokey" if value is None else "key", call=name, key=getattr(key, "__name__", key), count=len(a))
                if value is not None:
                    value = json.loads(json.dumps(value, default=str))
                    old = next((x for x in keys.all() if x["key"] == value), None)
                    if old and old["item"] != item:
                        raise ValueError(f"{name}: key {value!r} was used before with different details")
                    if old:
                        n, item = old["n"], None
                    else:
                        keys.add({"key": value, "n": n, "item": item})
            if item is not None:
                book.add(item)
            if reply is None and T.armed and not T.plan:
                T.send(t="plain", call=name)
            if callable(reply):
                return reply(n, *a, **k)
            return {"id": f"{name}-{n}", "ok": True} if reply is None else reply
        return self.external(name, serve, error)


def guarded(fn):
    try:
        return True, fn()
    except BaseException as e:
        return False, e


def call(fn, *a):
    r = fn(*a)
    if inspect.isawaitable(r):
        async def wait():
            return await r
        r = asyncio.run(wait())
    return r


def describe(e, scenario=None):
    text = f"{type(e).__name__}: {short(e, 200)}" if str(e) else type(e).__name__
    if isinstance(e, AssertionError):
        text = short(e, 200)
        if not text:
            last = traceback.extract_tb(e.__traceback__)[-1]
            text = f"failed: {last.line}"
    return text


def load(T, w, case):
    """The scenario's functions for one operation: the shared ones, then those of its class."""
    base = [T.project, os.path.join(T.project, "src")]
    sys.path[:] = [p for p in base if os.path.isdir(p)] + [p for p in sys.path if p not in ("", os.path.dirname(ME), *base)]
    text = Path(T.scenario).read_text("utf-8")
    m = types.ModuleType("crash_scenario")
    m.__file__ = T.scenario
    sys.modules["crash_scenario"] = m
    exec(compile(text, T.scenario, "exec"), m.__dict__)
    cases = [n for n, c in vars(m).items() if isinstance(c, type) and c.__module__ == "crash_scenario" and callable(getattr(c, "operation", None))]
    if callable(getattr(m, "operation", None)):
        cases.insert(0, "")
    parts = [m] + ([getattr(m, case)()] if case else [])
    T.ignore = [g for part in parts for g in getattr(part, "IGNORE", [])]
    if case is not None:
        for part in parts:
            if hasattr(part, "wire"):
                call(part.wire, w)
    return parts, cases


def rules_of(parts, prefixes):
    found = {}
    for part in parts:
        for n in vars(part) if isinstance(part, types.ModuleType) else dir(part):
            if n.startswith(prefixes) and callable(getattr(part, n)):
                found[n] = getattr(part, n)
    return list(found.items())


def child(root, project, scenario, phase, plan, opts, go, messages, case):
    box = os.path.join(root, "box")
    os.environ.update(TMPDIR=os.path.join(box, "tmp"), PYTHONDONTWRITEBYTECODE="1", CRASH_TEST="1")
    os.environ["PYTHONPATH"] = os.pathsep.join([project, os.path.join(project, "src"), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    sys.dont_write_bytecode = True
    os.chdir(os.path.join(box, "state"))
    T = Tracker(box, project, scenario, plan, opts, messages)
    install(T)
    try:
        w = World(T)
        ok, m = guarded(lambda: load(T, w, case))
        if not ok:
            traceback.print_exception(type(m), m, m.__traceback__)
            return T.send(t="broken", why=describe(m) if not isinstance(m, AssertionError) else "AssertionError while loading")
        parts, cases = m
        if phase == "cases":
            return T.send(t="cases", cases=cases)
        if phase == "setup":
            T.send(t="rules", rules=[n for n, _ in rules_of(parts, ("rule_", "always_"))], ignore=T.ignore)
            ok, e = guarded(lambda: [call(part.setup, w) for part in parts if hasattr(part, "setup")])
            if not ok:
                traceback.print_exception(type(e), e, e.__traceback__)
                return T.send(t="broken", why="setup failed: " + describe(e))
        elif phase in ("rules", "always"):
            for n, f in rules_of(parts, "always_" if phase == "always" else ("rule_", "always_")):
                ok, r = guarded(lambda: call(f, w))
                locked = not ok and phase == "always" and isinstance(r, sqlite3.OperationalError) and "locked" in str(r)
                why = None if locked or ok and r is not False else "returned False" if ok else describe(r)
                T.send(t="rule", name=n, text=short(inspect.getdoc(f) or n.split("_", 1)[1].replace("_", " "), 160), why=why)
        else:
            operation = parts[-1].operation
            again = getattr(parts[-1], "retry", operation)
            T.armed = phase == "operation"
            ok, r = guarded(lambda: call(again if phase == "retry" else operation, w))
            if isinstance(r, Refused):
                return
            if ok or isinstance(r, SystemExit) and not r.code:
                if not (ok and r is False):
                    threading._shutdown()
                    settle(T)
                    return T.send(t="end", how="returned")
                r = RuntimeError("returned False")
            T.armed = False
            why, leaves = describe(r) if not isinstance(r, AssertionError) else "AssertionError " + describe(r), isinstance(r, SystemExit)
            if phase == "operation" and not plan:
                traceback.print_exception(type(r), r, r.__traceback__)
            r = None
            T.send(t="end", how="raised", why=why, leaves=leaves)
            if go is None or leaves:
                return settle(T)
            # The program is still running, so it retries with whatever it holds in memory.
            # Collect first: this tool's wrappers can keep a dropped connection alive a little longer.
            gc.collect()
            os.read(go, 1)
            ok, r = guarded(lambda: call(again, w))
            ok = ok and r is not False or isinstance(r, SystemExit) and not r.code
            T.send(t="retried", why=None if ok else "returned False" if r is False else describe(r))
        settle(T)
    finally:
        T.armed = False


def settle(T):
    guarded(threading._shutdown)
    gc.collect()
    for f in list(T.streams):
        guarded(f.flush)
    T.armed = False
    guarded(atexit._run_exitfuncs)


# ---------------------------------------------------------------- the runner

def snapshot(folder, outside=None):
    """What is on disk now: files, SQLite tables, and calls the outside world received."""
    s, dbs = {}, []
    for top, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for f in files:
            p = os.path.join(top, f)
            rel = os.path.relpath(p, folder)
            try:
                if os.path.islink(p):
                    s["file", rel] = (0, os.readlink(p))
                    continue
                with open(p, "rb") as h:
                    head = h.read(16)
                    if head == b"SQLite format 3\0":
                        dbs.append(rel)
                        continue
                    st = os.fstat(h.fileno())
                    data = head + h.read(5_000_000)
                    s["file", rel] = (st.st_size, st.st_mtime_ns if st.st_size > 5_000_000 else hashlib.sha1(data).hexdigest(), data[:65536])
            except OSError:
                pass
    for rel in dbs:
        for tail in ("-journal", "-wal", "-shm"):
            s.pop(("file", rel + tail), None)
        # Read a copy: opening the real one would tidy up what the crash left.
        with tempfile.TemporaryDirectory() as t:
            for tail in ("", "-journal", "-wal"):
                if os.path.exists(os.path.join(folder, rel + tail)):
                    shutil.copy(os.path.join(folder, rel + tail), os.path.join(t, "x" + tail))
            try:
                c = sqlite3.connect(os.path.join(t, "x"))
                c.text_factory = lambda b: b.decode("utf-8", "replace")
                names = [n for n, in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
                for n in names:
                    found = c.execute('SELECT * FROM "%s"' % n.replace('"', '""'))
                    cols = [d[0] for d in found.description]
                    rows = sorted(found.fetchall(), key=repr)
                    s["table", n if len(dbs) == 1 else f"{rel}:{n}"] = (len(rows), hashlib.sha1(repr(rows).encode("utf-8", "replace")).hexdigest(), cols, rows[:2000])
                c.close()
            except sqlite3.Error:
                s["file", rel] = (os.path.getsize(os.path.join(folder, rel)), "unreadable")
    for f in sorted(os.listdir(outside)) if outside else []:
        if not f.startswith("."):
            with open(os.path.join(outside, f), encoding="utf-8") as h:
                lines = h.read().splitlines()
            s["calls", f[:-6]] = (len(lines), lines[-2:])
    return s


def some(items, n=3):
    return ", ".join(items[:n]) + (f" and {len(items) - n} more" if len(items) > n else "")


def row_changes(x, y):
    """Which rows differ, matched on the first column when it is unique."""
    if not y or x and x[2] != y[2]:
        return ""
    cols, old, new = y[2], x[3] if x else [], y[3]
    show = lambda row: "(" + short(", ".join(f"{c}={v!r}" for c, v in zip(cols, row)), 90) + ")"
    gone, came = [q for q in old if q not in new], [q for q in new if q not in old]
    was = {q[0]: q for q in gone}
    out = []
    if len(was) == len(gone) and len({q[0] for q in came}) == len(came):
        for q in [q for q in came if q[0] in was]:
            parts = [f"{c}={v!r} (was {u!r})" for c, v, u in zip(cols, q, was.pop(q[0])) if v != u]
            out.append(f"{cols[0]}={short(repr(q[0]), 30)}: {short(', '.join(parts), 90)}")
            came.remove(q)
        gone = list(was.values())
    # Rows equal to another row can't be told apart, so only the count shows those.
    return some(out + ["added " + show(q) for q in came] + ["removed " + show(q) for q in gone])


def content(x, y):
    """The part of a text file around the first change."""
    if not y or len(y) < 3 or b"\0" in y[2]:
        return ""
    if not y[2]:
        return "empty"
    old, new = (x[2] if x and len(x) > 2 else b""), y[2]
    at = next((i for i, (p, q) in enumerate(zip(old, new)) if p != q), min(len(old), len(new)))
    at = max(0, min(at, len(new)) - 20)
    text = new[at:at + 60].decode("utf-8", "replace")
    return "now " + ("..." if at else "") + repr(text) + ("..." if at + 60 < len(new) else "")


def differ(a, b):
    """Readable changes from a to b, and a rough signature for grouping."""
    text, sig = [], []
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k), b.get(k)
        if x == y:
            continue
        kind, name = k
        if kind == "calls":
            calls = [", ".join(f"{k}={v!r}" for k, v in c.items() if k != "args" or v) if isinstance(c, dict) else repr(c) for c in map(json.loads, y[1])]
            text.append(f"{name}: {y[0]} call{'s' * (y[0] != 1)}, {'last ' * (y[0] > 2)}" + " ".join(f"({short(c, 80)})" for c in calls))
            sig.append((k, y[0]))
        elif kind == "table":
            if not x or not y:
                text.append(f"table {name}: {'created' if not x else 'gone'}")
            else:
                detail = row_changes(x, y)
                text.append(f"table {name}: " + (f"{x[0]} to {y[0]} rows" if x[0] != y[0] else "rows changed") + (f", {detail}" if detail else ""))
            sig.append((k, y and y[0]))
        else:
            what = "created" if not x else "deleted" if not y else "changed"
            text.append(f"{name}: {what}" + (f", {y[0]} bytes" if y else "") + (f" (was {x[0]})" if x and y else "") + (f", {content(x, y)}" if content(x, y) else ""))
            sig.append((k, what))
    return text, tuple(map(str, sig))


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


def bring(safe, copy, file):
    """Put a scenario into the copy, with the small files beside it in .nobluff. Returns its path there."""
    rel = Path(safe.inside(file))
    beside = list(file.parent.iterdir()) if file.parent.name == ".nobluff" else []
    for f in [*beside, file]:
        if f == file or f.is_file() and not f.is_symlink() and not safe.ENV_FILE.match(f.name) and f.stat().st_size < 1 << 20:
            (copy / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(str(f), str(safe.target(copy, rel.parent / f.name)))
    return copy / rel


def spoiled_by(safe, *texts):
    """Say so when a left-out variable may explain a failure."""
    names = safe.missing(*texts)
    if names:
        print(f"\nCOULD NOT CHECK: the output names {', '.join(names)}, which was not passed on, so this may not be a real problem. Pass a test value: --env {names[0]}=test")
    return bool(names)


def own_python(given, root, fail):
    """The Python to run the project with: the one asked for, the active virtual environment, or the project's own."""
    if given:
        found = shutil.which(os.path.expanduser(given))
        return os.path.abspath(found) if found else fail(f"--python: no such program: {given}")
    if sys.prefix != sys.base_prefix:  # already in one
        return sys.executable
    active = os.environ.get("VIRTUAL_ENV")
    for folder in ([active] if active else []) + [os.path.join(str(root), n) for n in (".venv", "venv", "env")]:
        python = os.path.join(folder, "bin", "python")
        if os.path.isfile(os.path.join(folder, "pyvenv.cfg")) and os.access(python, os.X_OK):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                if not subprocess.run([python, "-c", "import sys; sys.exit(sys.version_info < (3, 8))"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20).returncode:
                    print(f"Using {python} (--python PATH picks another)", file=sys.stderr, flush=True)
                    return os.path.abspath(python)
    return sys.executable


def python_hint(text, python):
    """What to do when a package is missing. Empty when that is not the problem."""
    m = re.search(r"ModuleNotFoundError: No module named '([^']+)'", text)
    return f"\n{m.group(1)!r} can't be imported by {python}. If it is a package, use the project's virtual environment: --python PATH, such as --python .venv/bin/python" if m else ""


def switch_python(given, root, fail):
    """This script runs the project's code in its own process, so start again in the project's Python."""
    if os.environ.pop("NOBLUFF_PYTHON", None) is None:
        python = own_python(given, root, fail)
        if python != os.path.abspath(sys.executable):
            os.environ["NOBLUFF_PYTHON"] = "1"
            sys.stdout.flush()
            os.execv(python, [python, os.path.abspath(__file__), *sys.argv[1:]])


def cannot(message):
    raise Cannot(message)


def copy_project(a, dst, copies=1):
    """Copy the project and switch this process to an environment that points at the copy."""
    safe = Safety(a.root, a, fail=cannot)
    files = safe.survey()
    safe.check_size([(files, copies)])
    safe.copy(dst, files)
    env = safe.env(dst)
    os.environ.clear()
    os.environ.update(env)
    return safe


class Forked:
    """A forked child, in the shape that Safety stops."""
    def __init__(self, pid, place):
        self.pid, self.place, self.done = pid, place, False

    def ended(self):
        if not self.done:
            self.done = bool(os.waitpid(self.pid, os.WNOHANG)[0])
        return self.done

    def wait(self, timeout=None):
        if not self.done:
            os.waitpid(self.pid, 0)
            self.done = True


def fork(place):
    """Like Safety.start, for a fork. Returns None in the child."""
    with Safety.lock:
        Safety.starting = threading.get_ident()
        pid = os.fork()
        if not pid:  # the copies and the other processes belong to the parent
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(s, signal.SIG_DFL)
            Safety.starting, Safety.pending = None, None
            Safety.running.clear()
            Safety.temps.clear()
            os.setsid()
            return None
        p = Forked(pid, place)
        Safety.running.append(p)
        Safety.starting = None
        if Safety.pending:
            Safety._signal(Safety.pending, None)
    return p


class Runner:
    def __init__(self, a, root):
        self.a, self.count, self.case, self.root = a, 0, None, root
        self.box, self.start = os.path.join(self.root, "box"), os.path.join(self.root, "start")
        self.project = os.path.join(self.root, "project")
        self.scenario, self.whys = os.path.abspath(a.scenario), []
        self.made, self.called = set(), set()

    def reset(self, first=False):
        shutil.rmtree(self.box, ignore_errors=True)
        if first:
            for d in ("state", "outside", "tmp"):
                os.makedirs(os.path.join(self.box, d))
        else:
            shutil.copytree(self.start, self.box, symlinks=True)

    def messages(self, path):
        try:
            text = Path(path).read_text("utf-8")
        except FileNotFoundError:
            return []
        return [json.loads(x) for x in text.splitlines(True) if x.endswith("\n")]

    def phase(self, name, plan=None, between=None):
        """Run one phase in its own process. between() runs while a failed operation waits to retry."""
        self.count += 1
        msg = os.path.join(self.root, f"messages-{self.count}")
        sys.stdout.flush()
        sys.stderr.flush()
        r, w = os.pipe()
        p = fork(self.root)
        if not p:
            try:
                os.close(w)
                log = os.open(os.path.join(self.root, "log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
                null = os.open(os.devnull, os.O_RDONLY)
                os.dup2(null, 0)
                os.dup2(log, 1)
                os.dup2(log, 2)
                child(self.root, self.project, self.scenario, name, plan, self.a, r if between else None, msg, self.case)
            except BaseException:
                traceback.print_exc()
            finally:
                guarded(sys.stdout.flush)
                guarded(sys.stderr.flush)
                os._exit(0)
        os.close(r)
        end, late, waiting = time.monotonic() + self.a.timeout, False, bool(between)
        pause = 0.001
        try:
            while not p.ended():
                if waiting and any(m["t"] == "end" and m["how"] == "raised" and not m["leaves"] for m in self.messages(msg)):
                    waiting = False
                    between()
                    os.write(w, b"g")
                    end = time.monotonic() + self.a.timeout
                if time.monotonic() > end:
                    late = True
                    break
                time.sleep(pause)
                pause = min(pause * 1.1, 0.004) if time.monotonic() < end - self.a.timeout + 0.1 else 0.02
        finally:
            os.close(w)
            Safety.stop(p)
        out = self.messages(msg)
        if os.path.exists(msg):
            os.unlink(msg)
        if late:
            out.append({"t": "late"})
        no = next((m for m in out if m["t"] == "refused"), None)
        if no:
            raise Cannot(f"{no['site']} tried to {no['what']}\n  {no['why']}")
        bad = next((m for m in out if m["t"] == "broken"), None)
        if bad:
            raise Cannot(f"the scenario does not load or set up: {bad['why']}{python_hint(bad['why'], sys.executable)}\n{self.log_tail()}")
        return out

    def log_tail(self, n=12):
        try:
            lines = Path(self.root, "log").read_text("utf-8", "replace").splitlines()
        except FileNotFoundError:
            return ""
        return "\n".join("  | " + x[:200] for x in lines[-n:])

    def rules(self, phase="rules"):
        out = self.phase(phase)
        got = [m for m in out if m["t"] == "rule"]
        if any(m["t"] == "late" for m in out):
            got.append({"name": "late", "text": "the rules finish checking", "why": f"no answer in {self.a.timeout:g}s"})
        elif phase == "rules" and len(got) < len(self.names):
            got.append({"name": "died", "text": "the rules finish checking", "why": "the checking process died"})
        return got

    def look(self):
        return snapshot(os.path.join(self.box, "state"), os.path.join(self.box, "outside"))

    def cases(self):
        self.safe = copy_project(self.a, self.project)
        real = os.path.realpath(self.scenario)
        if self.safe.under(real, self.safe.root):  # run the copy of the scenario, so its __file__ doesn't lead to the real project
            self.scenario = str(bring(self.safe, Path(self.project), Path(real)))
        self.reset(first=True)
        found = next((m["cases"] for m in self.phase("cases") if m["t"] == "cases"), None)
        if found is None:
            raise Cannot(f"the scenario did not load\n{self.log_tail()}")
        if not found:
            raise Cannot("the scenario needs a function called operation(w), or classes that have one")
        if self.a.only and self.a.only not in found:
            raise Cannot(f"no operation class called {self.a.only}; found {', '.join(filter(None, found)) or 'none'}")
        return [self.a.only] if self.a.only else found

    def prepare(self, case):
        self.case = case
        shutil.rmtree(self.start, ignore_errors=True)
        self.reset(first=True)
        out = self.phase("setup")
        info = next((m for m in out if m["t"] == "rules"), None)
        if not info or out[-1]["t"] == "late":
            raise Cannot(f"setup did not finish\n{self.log_tail()}")
        self.names = info["rules"]
        self.ignore = info["ignore"]
        if not self.names:
            raise Cannot("the scenario has no rules; add functions named rule_... or always_...")
        self.always = any(n.startswith("always_") for n in self.names)
        shutil.copytree(self.box, self.start, symlinks=True)
        self.before = self.look()

        first = self.rules()
        early = [m for m in first if m["why"] and m["name"].startswith("always_")]
        if early:
            raise Cannot(f"always_ rules must hold before the operation too, and this one doesn't: {early[0]['text']} ({early[0]['why']})")
        self.weak = not any(m["why"] for m in first)

        self.reset()
        out = self.phase("operation")
        end = next((m for m in out if m["t"] == "end"), None)
        if not end or end["how"] != "returned":
            why = end["why"] if end else "it did not finish"
            plain = sorted({m["call"] for m in out if m["t"] == "plain"})
            hint = "".join(f"\nThe fake {n} answered {{'id': '{n}-1', 'ok': True}}, the default. If the real service answers something else, such as a plain id, "
                           f"say so: w.fake({n!r}, reply=\"ch_1\"), or reply=lambda n, *a, **k: f\"ch_{{n}}\"" for n in plain)
            raise Cannot(f"the operation fails with no crash at all: {why}{hint}\n{self.log_tail()}")
        void = {m["n"] for m in out if m["t"] == "void"}
        self.steps = [m for m in out if m["t"] == "step" and m["n"] not in void]
        self.unseen = sorted({(m["what"], m["site"]) for m in out if m["t"] == "unseen"})
        self.unsynced = sorted({(m["site"], m["path"]) for m in out if m["t"] == "unsynced"})
        self.clean = self.look()
        pick = lambda t: {m["call"]: m for m in out if m["t"] == t}
        self.uncalled = sorted(set(pick("made")) - set(pick("called")))
        self.made |= set(pick("made"))
        self.called |= set(pick("called"))
        self.uncaught = sorted({(m["site"], m["kind"], m["call"]) for m in out if m["t"] == "uncaught"})
        self.nokey = sorted(set(pick("nokey")) & set(pick("key")))
        for name, m in pick("nokey").items():
            if name not in self.nokey:
                raise Cannot(f"w.fake({name!r}, key={m['key']!r}): no call had that key; the last one had {m['count']} positional arguments.\n"
                             "  If the key is passed by position, give its position (key=2) or like=the_real_function.\n"
                             "  If the code sends no key, remove key= so the fake acts like the real service.")
        broken = [m for m in self.rules() if m["why"]]
        if broken:
            raise Cannot("these rules fail with no crash at all. Fix the code or the scenario first:\n"
                         + "\n".join(f"  {m['text']}: {m['why']}" for m in broken))
        if not self.steps:
            raise Cannot("the operation made no step this tool can see (files, sqlite3, subprocess, w.fake, w.external), so there is nothing to stop")

    def points(self):
        kinds = set(self.a.kinds.split(","))
        every = [(s, p) for s in self.steps for p in s["points"] if p.split()[0] in kinds and self.a.step in (None, s["n"])]
        if not every:
            raise Cannot(f"no such step; the clean run had steps {self.steps[0]['n']} to {self.steps[-1]['n']}")
        if len(every) <= self.a.max_points:
            return every, len(every)
        groups = {}
        for i, (s, p) in enumerate(every):
            groups.setdefault((s["kind"], s["site"], p), []).append(i)
        rank = {}
        for ids in groups.values():
            for r, i in enumerate(sorted(ids, key=lambda i: (i != ids[0], i != ids[-1]))):
                rank[i] = r if r < 2 else 2
        order = sorted(range(len(every)), key=lambda i: (rank[i], int(hashlib.sha1(str(i).encode()).hexdigest(), 16)))
        return [every[i] for i in sorted(order[:self.a.max_points])], len(every)

    def retry(self, r):
        out = self.phase("retry")
        end = next((m for m in out if m["t"] == "end"), None)
        if out and out[-1]["t"] == "late":
            r["hung"] = True
        r["retry"] = None if end and end["how"] == "returned" else end["why"] if end else "never finished"

    def judge(self, r):
        r["broken"] = [m for m in self.rules() if m["why"]]
        if r.get("hung"):
            r["broken"].insert(0, {"text": "a retry finishes", "why": f"still running after {self.a.timeout:g}s"})
        r["end"] = self.look()

    def note_state(self, r):
        r["seen"] = self.look()
        r["left"], r["sig"] = differ(self.before, r["seen"])
        if self.always:
            r["early"] = [m for m in self.rules("always") if m["why"]]

    def attempt(self, s, how):
        self.reset()
        r = {"step": s, "how": how, "early": [], "retry": None, "hidden": False}
        plan = {"n": s["n"], "is": [s["kind"], s["site"]], "how": how}
        out = self.phase("operation", plan, (lambda: self.note_state(r)) if how.startswith("error") else None)
        kinds = [m["t"] for m in out]
        if "hit" not in kinds or "drift" in kinds:
            r["untried"] = "the steps came in a different order this time"
            return r
        end = next((m for m in out if m["t"] == "end"), None)
        again = next((m for m in out if m["t"] == "retried"), None)
        if how.startswith("kill") or end and end.get("leaves"):
            self.note_state(r)
            self.retry(r)
        elif end and end["how"] == "raised":
            r["retry"] = again["why"] if again else "never finished"
            r["hung"] = "late" in kinds
        elif end:
            # The operation swallowed the error, so a real caller would not retry.
            self.note_state(r)
            silent = [m for m in self.rules() if m["why"]]
            if silent:
                self.retry(r)
                self.judge(r)
                if not r["broken"]:
                    r["hidden"], r["broken"] = True, silent
                return r
        else:
            r["untried"] = f"the operation did not finish in {self.a.timeout:g}s after the error"
            return r
        self.judge(r)
        return r


HOW = {"kill before": "killed just before", "kill halfway": "killed halfway through", "kill after": "killed just after",
       "error before": "error, nothing happened, at", "error halfway": "disk full halfway through",
       "error after": "it worked but the reply was lost, at"}


def at(s):
    return f"step {s['n']}  {s['site']}  {s['label']}"


def where(r):
    if not r["step"]:
        return "finished with no crash, then retried"
    how, when, *which = r["how"].split(" ", 2)
    return HOW[f"{how} {when}"] + " " + at(r["step"]) + (f"  ({which[0]})" if which else "")


def outcome(r):
    return r["sig"], r["retry"], [m["text"] for m in r["broken"] + r["early"]]


def moments(g, steps):
    """One line per moment. Just after a step and just before the next are the same moment if nothing differs."""
    order = [s["n"] for s in steps]
    out, i = [], 0
    while i < len(g):
        r, q = g[i], next((q for q in g[i + 1:] if q["how"] == "kill before"), None)
        if r["how"] == "kill after" and q and order.index(q["step"]["n"]) == order.index(r["step"]["n"]) + 1 and outcome(q) == outcome(r):
            out.append(f"killed between {at(r['step'])}\n{' ' * 12}and {at(q['step'])}")
            g = [x for x in g if x is not q]
        else:
            out.append(where(r))
        i += 1
    return out


def doubled(r, clean):
    """Whether more calls or rows were left than after a clean run. Work done twice and work that is missing are different problems."""
    end = r["seen"] if r["hidden"] else r["end"]
    return any(v[0] > (clean[k][0] if k in clean else 0) for k, v in end.items() if k[0] in ("calls", "table"))


def group(results, steps, clean):
    """Join points that break the same rule in the same way and either stop at the same source line or leave the same state."""
    order = {s["n"]: i for i, s in enumerate(steps)}
    groups = []
    for r in results:
        rules = {(m["text"], doubled(r, clean)) for m in r["broken"]} | {"early " + m["text"] for m in r["early"]}
        if not rules:
            continue
        s = r["step"]
        # Just before a step is the moment after the step that came before it.
        if s and r["how"] == "kill before":
            s = steps[order[s["n"]] - 1] if order[s["n"]] else None
        marks = {("state", r["hidden"], x, r["sig"]) for x in rules} | ({("line", r["hidden"], x, s["site"]) for x in rules} if s else set())
        same = [g for g in groups if g[0] & marks]
        groups = [g for g in groups if not g[0] & marks]
        groups.append((marks.union(*(g[0] for g in same)), [x for g in same for x in g[1]] + [r]))
    place = {id(r): i for i, r in enumerate(results)}
    return sorted((sorted(g[1], key=lambda r: place[id(r)]) for g in groups), key=lambda g: (g[0]["hidden"], -len(g)))


def listing(title, g, every, steps):
    print(f"\n{title}")
    seen = {}
    for r in g:
        for words, ms in (("", r["broken"]), (" right after the crash", r["early"])):
            for m in ms:
                seen.setdefault((words, m["text"]), (m["why"], r))
    for (words, text), (why, _) in seen.items():
        print(f"  Rule broken{words}: {text}  ({why})")
    print("  When:")
    lines = moments(g, steps)
    for x in lines if every else lines[:6]:
        print(f"    {x}")
    if len(lines) > 6 and not every:
        print(f"    and {len(lines) - 6} more like it (--all lists them)")
    # Show the first point whose retry went wrong; it explains more than one the retry repaired.
    r = next((r for r in g if r["broken"] and r["step"]), g[0])
    if len(lines) > 1:
        print(f"  Example: {moments([r], steps)[0]}")
    print("  Left behind:" + ("".join(f"\n    {x}" for x in r["left"][:6]) or " nothing had changed") + (f"\n    and {len(r['left']) - 6} more" if len(r["left"]) > 6 else ""))
    if not r["broken"]:
        print("  A retry repaired this, but anyone reading in between sees the broken state.")
    elif r["hidden"]:
        print("  The operation hid the error and returned normally, so nothing tells the caller to retry. A retry would repair it.")
    else:
        print(f"  Then the retry: {'raised ' + r['retry'] if r['retry'] else 'returned normally'}")


def run_scenario(a):
    if not os.path.isfile(a.scenario):
        raise Cannot(f"no such scenario: {a.scenario}")
    if not os.path.isdir(a.root):
        raise Cannot(f"no such folder: {a.root}")
    if sys.flags.optimize:
        raise Cannot("Python runs with -O, which removes the asserts in your rules")
    if not set(a.kinds.split(",")) <= {"kill", "error"}:
        raise Cannot("--kinds takes kill, error or kill,error")
    try:
        ast.parse(Path(a.scenario).read_text("utf-8"))
    except (SyntaxError, ValueError) as e:
        raise Cannot(f"the scenario is not valid Python: {e}")
    # Every phase is a fork; keep the collector away from what they share, so forks stay cheap.
    gc.collect()
    gc.freeze()
    with workspace(a) as root:
        R = Runner(a, root)
        cases, codes = R.cases(), []
        for case in cases:
            if len(cases) > 1:
                print(f"{chr(10) * bool(codes)}=== {case or 'operation'}")
            try:
                codes.append(run_case(R, a, case))
            except Cannot as e:
                if len(cases) == 1:
                    raise
                print(f"COULD NOT CHECK: {e}")
                codes.append(2)
        if len(cases) > 1:
            word = {0: "rules held", 1: "see above", 2: "could not check"}
            print("\n=== All operations\n" + "\n".join(f"  {case or 'operation'}: {word[c]}" for case, c in zip(cases, codes)))
        if 1 in codes and spoiled_by(R.safe, Path(R.root, "log").read_text("utf-8", "replace"), *R.whys):
            return 2
        if 1 not in codes and R.made and not R.called:
            raise Cannot(f"no fake was ever called ({', '.join(sorted(R.made))}), so the calls were not tested. Check that wire() replaces the name the code really uses, or remove the fakes")
        return 1 if 1 in codes else max(codes)


@contextlib.contextmanager
def workspace(a):
    safe = Safety(a.root, a, fail=cannot)
    if a.keep:
        root = os.path.realpath(tempfile.mkdtemp(prefix="crashtest-"))
        try:
            yield root
        finally:
            print(f"Kept {root}")
    else:
        with safe.temp("crashtest-") as root:
            yield str(root)


def run_case(R, a, case):
    R.prepare(case)
    print(f"Clean run: {len(R.steps)} step{'s' * (len(R.steps) != 1)}, {len(R.names)} rule{'s' * (len(R.names) != 1)}")
    for s in R.steps if a.all or len(R.steps) <= 25 else R.steps[:25]:
        print(f"  {s['n']:>3}  {s['site']}  {s['label']}")
    if len(R.steps) > 25 and not a.all:
        print(f"       and {len(R.steps) - 25} more (--all lists them)")
    chosen, total = R.points()

    results = []
    usual = None
    if a.step is None:
        # What a retry does when nothing went wrong. Some code rightly refuses the second time.
        r = {"step": None, "how": "finished", "early": [], "retry": None, "hidden": False}
        r["left"], r["sig"] = differ(R.before, R.clean)
        R.reset()
        R.phase("operation")
        R.retry(r)
        usual = r["retry"]
        R.judge(r)
        results.append(r)
    for s, how in chosen:
        results.append(R.attempt(s, how))
    untried = [r for r in results if "untried" in r]
    tried = [r for r in results if "untried" not in r]
    crash = [r for r in tried if r["step"]]
    groups = group(tried, R.steps, R.clean)
    R.whys += [str(m["why"]) for r in tried for m in r["broken"] + r["early"]] + [r["retry"] or "" for r in tried]
    for i, g in enumerate(groups, 1):
        listing(f"{'CHECK THIS' if g[0]['hidden'] else 'PROBLEM'} {i}", g, a.all, R.steps)

    kind = lambda why: (why or "").split(":")[0]
    fine = [r for r in tried if not r["broken"]]
    refusing = [r for r in fine if r["retry"] and kind(r["retry"]) != kind(usual)]
    if refusing:
        print("\nCHECK THIS  the retry fails, though every rule holds. Is the caller stuck?")
        for r in refusing[:4]:
            print(f"    {where(r)}: {r['retry']}")
        if len(refusing) > 4:
            print(f"    and {len(refusing) - 4} more")
    notes = []
    if R.weak:
        notes.append("WEAK RULES: every rule also holds if the operation never runs, so lost work would go unseen. Add a rule that says the work got done.")
    extra = {}
    for r in fine:
        for k in r["end"]:
            if k[0] == "file" and k not in R.clean:
                extra.setdefault(re.sub(r"tmp\w+", "tmp*", re.sub(r"(?<=[._-])\w*\d\w*", "*", k[1])), []).append(r)
    if extra:
        names = sorted(extra)
        notes.append(f"Files a clean run doesn't leave: {', '.join(names[:4])}{' and more' if len(names) > 4 else ''} (after {max(map(len, extra.values()))} points). Harmless unless they pile up.")
    for site, kind_, name in R.uncaught[:5]:
        notes.append(f"UNTRIED ERROR: {site} catches {kind_}, which the fake {name} never raises. If the real client raises it, pass error=[...] and run again.")
    for name in R.nokey:
        notes.append(f"Some calls to {name} had no key, so nothing stops those from being repeated.")
    for name in R.uncalled:
        notes.append(f"The fake {name} was never called. Check that it replaces the name the code really uses.")
    for site, path in R.unsynced[:3]:
        notes.append(f"{site} renames onto {path} with no fsync of the data first. That is safe when the process dies, but not in a power cut.")
    for what, site in R.unseen[:5]:
        notes.append(f"NOT STEPPED THROUGH: {what} {site}".rstrip())
    if R.ignore:
        notes.append(f"Ignored on request: {', '.join(R.ignore)}")
    if notes:
        print("\nNotes")
        for n in notes:
            print(f"  {n}")
    if a.step is not None:
        print(f"\nOutput of the code\n{R.log_tail(40) or '  (none)'}")

    kills = sum(r["how"].startswith("kill") for r in crash)
    print(f"\nTried {len(crash)} of {total} points: {kills} kill{'s' * (kills != 1)}, {len(crash) - kills} error{'s' * (len(crash) - kills != 1)}, over "
          f"{len({r['step']['n'] for r in crash})} of {len(R.steps)} steps." + ("" if a.step is not None else " Also one plain repeat."))
    if len(chosen) < total:
        print(f"Points were sampled. Use --max-points {total} to try them all.")
    for why in sorted({r["untried"] for r in untried}):
        print(f"Could not try {sum(r['untried'] == why for r in untried)} points: {why}.")
    problems = sum(not g[0]["hidden"] for g in groups)
    checks = len(groups) - problems + bool(refusing)
    if problems or checks:
        parts = [f"{problems} problem{'s' * (problems != 1)}"] * bool(problems) + [f"{checks} to check"] * bool(checks)
        print("NOT SAFE TO RETRY: " + ", ".join(parts) if problems else "LOOK AT THIS: " + parts[0])
        return 1
    if untried or not crash:
        print("INCOMPLETE: no rule broke, but some points were not tried")
        return 2
    print("RULES HELD at every point tried")
    return 0


# ---------------------------------------------------------------- any language

def shell(cmd, cwd, timeout, log):
    p = Safety.start(cmd, cwd, dict(os.environ), stdout=log, stderr=subprocess.STDOUT)
    try:
        return p.wait(timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        Safety.stop(p)


def run_and_kill(cmd, cwd, timeout, log, delay=None, lines=None):
    """Returns killed, exit code, seconds, lines seen."""
    began = time.monotonic()
    p = Safety.start(cmd, cwd, dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    fd, seen, killed = p.stdout.fileno(), 0, False
    try:
        while True:
            now = time.monotonic() - began
            limit = min(timeout, delay if delay is not None else timeout)
            if now >= limit:
                killed = p.poll() is None
                if delay is None or delay > timeout:
                    return None, None, now, seen
                break
            if not select.select([fd], [], [], min(limit - now, 0.05))[0]:
                if p.poll() is not None:
                    break
                continue
            data = os.read(fd, 1 if lines is not None else 65536)
            if not data:
                try:
                    p.wait(max(0, limit - (time.monotonic() - began)))
                except subprocess.TimeoutExpired:
                    continue
                break
            log.write(data)
            seen += data.count(b"\n")
            if lines is not None and seen >= lines:
                killed = p.poll() is None
                break
        return killed, p.poll(), time.monotonic() - began, seen
    finally:
        Safety.stop(p)
        p.stdout.close()


def run_command(a):
    if a.tries < 1:
        raise Cannot("--tries must be at least 1")
    if not os.path.isdir(a.root):
        raise Cannot(f"no such folder: {a.root}")
    with workspace(a) as root:
        return kill_command(a, root)


def kill_command(a, root):
    work, start, logfile = os.path.join(root, "work"), os.path.join(root, "start"), os.path.join(root, "log")
    log = open(logfile, "ab", buffering=0)

    def tail(n=8):
        return "\n".join("  | " + x[:200] for x in Path(logfile).read_text("utf-8", "replace").splitlines()[-n:])

    def fresh():
        shutil.rmtree(work, ignore_errors=True)
        shutil.copytree(start, work, symlinks=True)

    def check():
        at = os.path.getsize(logfile)
        code = shell(a.check, work, a.timeout, log)
        with open(logfile, "rb") as f:
            f.seek(at)
            said = f.read().decode("utf-8", "replace").strip().splitlines()
        return code == 0, said[-1][:200] if said else f"exit {code}" if code is not None else f"no answer in {a.timeout:g}s"
    try:
        safe = copy_project(a, work, a.tries + 5)
        a.run, a.check, a.setup, a.retry = (safe.rewrite(x, work) if x else x for x in (a.run, a.check, a.setup, a.retry))
        retry_cmd = a.retry or a.run
        if a.setup and shell(a.setup, work, a.timeout, log) != 0:
            raise Cannot(f"the setup command failed\n{tail()}")
        shutil.copytree(work, start, symlinks=True)
        before = snapshot(work)
        weak = check()[0]
        took, count = [], 0
        for _ in range(2):
            fresh()
            killed, code, secs, count = run_and_kill(a.run, work, a.timeout, log)
            if killed is None:
                raise Cannot(f"the command did not finish in {a.timeout:g}s with no kill")
            if code != 0:
                raise Cannot(f"the command fails with no kill at all (exit {code})\n{tail()}")
            took.append(secs)
        ok, said = check()
        if not ok:
            raise Cannot(f"the check fails with no kill at all: {said}")
        idle = weak and not differ(before, snapshot(work))[0]
        if a.by == "lines":
            if not count:
                raise Cannot("the command printed no lines, so there is nothing to count; use --by time")
            pick = sorted({max(1, round(count * (i + 1) / a.tries)) for i in range(a.tries)}) if count > a.tries else range(1, count + 1)
            moments = [("lines", n) for n in pick]
        else:
            moments = [("delay", 1.1 * min(took) * (i + 0.5) / a.tries) for i in range(a.tries)]
        if idle:
            raise Cannot("the command changed no file in its folder and the check passes without it, so nothing was tested. Keep its state in the current folder, and check that the work got done")
        print(f"Clean run: {max(took):.2f}s, {count} lines")

        bad, killed_n, early, late = {}, 0, 0, 0

        def record(name):
            text, sig = differ(before, snapshot(work))
            code = shell(retry_cmd, work, a.timeout, log)
            ok, said = check()
            if code is None:
                ok, said = False, f"the retry was still running after {a.timeout:g}s"
            if not ok:
                bad.setdefault(sig, []).append((name, text, code, said))

        shell(retry_cmd, work, a.timeout, log)
        ok, said = check()
        if not ok:
            bad[("repeat",)] = [("finished with no kill, then run again", ["everything a clean run leaves"], 0, said)]
        for kind, at in moments:
            fresh()
            killed, code, secs, seen = run_and_kill(a.run, work, a.timeout, log, **{kind: at})
            if killed is None:
                late += 1
                continue
            if killed:
                killed_n += 1
            else:
                early += 1
            name = f"killed after line {at}" if kind == "lines" else f"killed after {at:.3f}s"
            record(name if killed else f"finished before the kill ({name[7:]}), then run again")
        for i, g in enumerate(sorted(bad.values(), key=len, reverse=True), 1):
            name, text, code, said = g[0]
            print(f"\nPROBLEM {i}\n  Check failed: {said}\n  When:")
            for x in g[:6]:
                print(f"    {x[0]}")
            if len(g) > 6:
                print(f"    and {len(g) - 6} more like it")
            print(f"  Left behind: {'; '.join(text[:6]) or 'nothing had changed'}")
            print(f"  Then the retry: {'never finished' if code is None else f'exit {code}'}")
        if weak:
            print("\nWEAK CHECK: it also passes if the command never runs, so lost work would go unseen.")
        print(f"\nKilled it {killed_n} times ({len(moments)} planned, {early} finished first{f', {late} timed out' if late else ''}). Also one plain repeat.")
        print("These are samples in time, not every step. A narrow gap can be missed.")
        if bad:
            if spoiled_by(safe, Path(logfile).read_text("utf-8", "replace")):
                return 2
            print(f"NOT SAFE TO RETRY: {len(bad)} problem{'s' * (len(bad) != 1)}")
            return 1
        if not killed_n:
            raise Cannot("it always finished before the kill, so nothing was tested. Use more --tries, --by lines, or more work in --setup")
        print("CHECK PASSED after every kill tried")
        return 0
    finally:
        log.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", metavar="{run,cmd,template}")
    sub.add_parser("template", help="print a scenario file to fill in")
    p = sub.add_parser("run", help="stop Python code at every step it takes")
    p.add_argument("scenario")
    p.add_argument("--step", type=int, help="try only this step, and show what the code printed")
    p.add_argument("--python", metavar="PATH", help="Python that can import the project. Default: the active virtual environment, else .venv, else this Python")
    p.add_argument("--only", metavar="NAME", help="with several operation classes, try only this one")
    p.add_argument("--kinds", default="kill,error", help="kill, error or kill,error (default both)")
    p.add_argument("--max-points", type=int, default=400, help="sample if there are more points than this (default 400)")
    p.add_argument("--remote-db", action="store_true", help="sqlite3 stands in for a database server: also lose the reply after a statement or commit")
    p.add_argument("--allow-network", action="store_true", help="let the code open real connections, many times over")
    p.add_argument("--all", action="store_true", help="list every step and point")
    c = sub.add_parser("cmd", help="kill any command at many moments")
    c.add_argument("--run", required=True, help="the command to kill; keep its state in the current folder")
    c.add_argument("--check", required=True, help="command that exits 0 only when the result is right")
    c.add_argument("--setup", help="command that makes the starting state")
    c.add_argument("--retry", help="how to retry (default: the --run command)")
    c.add_argument("--by", choices=["time", "lines"], default="time", help="kill after a growing delay, or after the Nth line of output")
    c.add_argument("--tries", type=int, default=20, help="how many kills to plan (default 20)")
    for x in (p, c):
        x.add_argument("--root", default=".", help="project folder to copy (default: current folder)")
        x.add_argument("--timeout", type=float, default=20, help="seconds allowed for each run (default 20)")
        x.add_argument("--keep", action="store_true", help="keep the temporary folder")
        Safety.options(x)
    a = ap.parse_args()
    if not a.cmd:
        ap.error("choose run, cmd or template")
    if a.cmd == "template":
        print(TEMPLATE, end="")
        return 0
    if a.timeout <= 0 or getattr(a, "max_points", 1) < 1:
        ap.error("--timeout and --max-points must be above 0")
    try:
        if a.cmd == "run":
            switch_python(a.python, a.root, cannot)
        return run_scenario(a) if a.cmd == "run" else run_command(a)
    except Cannot as e:
        print(f"COULD NOT CHECK: {e}")
        return 2
    except Exception as e:  # a crash here must not look like a finding
        traceback.print_exc()
        print(f"COULD NOT CHECK: internal error, {type(e).__name__}: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
