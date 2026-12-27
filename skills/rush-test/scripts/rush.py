#!/usr/bin/env python3
"""Check that things still come out right when two people do them at once.

A scenario file gives a setup, two or more actions and rules that must hold afterwards.
Python actions run in threads that this script pauses and resumes at chosen points, so a
failure can be replayed. HTTP requests and commands are released together, over many rounds.
Standard library only."""
import argparse
import builtins
import collections
import contextlib
import dis
import functools
import gc
import http.client
import inspect
import io
import ipaddress
import itertools
import json
import linecache
import os
import random
import re
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import warnings
import _thread
from pathlib import Path
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:
    fcntl = None

STALL = 1.5        # seconds without a step before a paused action is let go to unblock the running one
MAX_STEPS = 200000
GRACE = 30         # schedules tried after a confirmed failure, to pick up other failures nearby
FAIR = 2000        # points in a row before others get a turn, so a loop that waits for a flag can end
REAL_SLEEP = time.sleep
REAL_OPEN = io.open
SELF = str(Path(__file__).resolve())


class Bad(Exception):
    """The check could not be made."""


# ---------------------------------------------------------------- scenario file API

SCENARIOS = []


class Result:
    """What one action did. ok, value, error, and for HTTP status/text/json(), for commands code/text."""

    def __init__(self, ok=False, value=None, error=None, status=None, code=None, text="", at=None):
        self.ok, self.value, self.error, self.status, self.code, self.text, self.at = ok, value, error, status, code, text, at

    def json(self):
        return json.loads(self.text)

    def problem(self):
        """Short name of what went wrong, or None. Used to spot errors that only overlap causes."""
        if self.ok:
            return None
        if self.error:
            return self.error.split(":")[0]
        return f"HTTP {self.status}" if self.status is not None else f"exit {self.code}"

    def __repr__(self):
        if self.error:
            return f"raised {self.error}"
        if self.status is not None:
            return f"HTTP {self.status} {short(self.text, 100)}".rstrip()
        if self.code is not None:
            return f"exit {self.code} {short(self.text, 100)}".rstrip()
        return f"returned {short(repr(self.value), 100)}"


class World(types.SimpleNamespace):
    """Fresh for every run. Put anything on it. w.dir is an empty temporary folder."""

    def request(self, method, path, json=None, data=None, headers=None):
        if not self.site:
            raise Bad("w.get, w.post and w.request need scenario(..., url=\"http://127.0.0.1:PORT\")")
        sock = self.site.connect(self.hang)
        try:
            sock.sendall(self.site.raw(method, path, json, data, headers))
            return answer(sock, method)
        finally:
            sock.close()

    def get(self, path, **k):
        return self.request("GET", path, **k)

    def post(self, path, **k):
        return self.request("POST", path, **k)


Action = collections.namedtuple("Action", "name kind what allow family")


class Scenario:
    def __init__(self, name, url=None, start=None, restart=False):
        if any(s.name == name for s in SCENARIOS):
            raise Bad(f"two scenarios are called {name!r}")
        self.name, self.start, self.restart = name, start, restart
        self.site = Site(url) if url else None
        if start and not url:
            raise Bad("start= needs url=, so the script knows when the app is up")
        if restart and not start:
            raise Bad("restart=True needs start=, because the script can only restart an app it started")
        self.actions, self.rules = [], []
        self._setup = self._outcome = None
        SCENARIOS.append(self)

    def _add(self, name, kind, what, times, allow):
        if times < 1:
            raise Bad(f"times must be 1 or more for {name!r}")
        for i in range(times):
            n = f"{name} #{i + 1}" if times > 1 else name
            if any(a.name == n for a in self.actions):
                raise Bad(f"two actions are called {n!r}")
            self.actions.append(Action(n, kind, what, tuple(allow), name))

    def setup(self, fn):
        self._setup = fn
        return fn

    def action(self, name, times=1, allow=()):
        """Python action: fn(w). allow= lists exception types that are a fine way to end."""
        def keep(fn):
            if inspect.iscoroutinefunction(fn):
                raise Bad(f"{name!r} is async. Async code can't be paused here; test it through its HTTP API with s.request")
            self._add(name, "python", fn, times, allow)
            return fn
        return keep

    def request(self, name, method, path, json=None, data=None, headers=None, times=1, allow=()):
        """HTTP action. path, json, data, headers and single header values may be functions of w, called after setup.
        allow= lists status codes of 400 or more that are a fine answer."""
        if not self.site:
            raise Bad("s.request needs scenario(..., url=\"http://127.0.0.1:PORT\")")
        site = self.site

        def build(w):
            fill = lambda x: x(w) if callable(x) else x
            try:
                head = {k: fill(v) for k, v in (fill(headers) or {}).items()}
                return site.raw(method, fill(path), fill(json), fill(data), head)
            except Bad:
                raise
            except Exception as e:
                raise Bad(f"could not build the request {name!r}: {type(e).__name__}: {short(e, 200)}")
        if not any(callable(x) for x in (path, json, data, headers, *(headers.values() if isinstance(headers, dict) else ()))):
            build(None)          # nothing depends on setup, so report mistakes now
        self._add(name, "http", (method, build), times, allow)

    def command(self, name, argv, times=1, allow=()):
        """Command action, run from the project copy. allow= lists non-zero exit codes that are fine."""
        self._add(name, "command", shlex.split(argv) if isinstance(argv, str) else [str(x) for x in argv], times, allow)

    def rule(self, name):
        """fn(w, results): return True or False, or use assert."""
        def keep(fn):
            self.rules.append((name, fn))
            return fn
        return keep

    def outcome(self, fn):
        """fn(w, results): the end state as plain data. It must match some one-at-a-time order."""
        self._outcome = fn
        return fn

    def check(self):
        if len(self.actions) < 2:
            raise Bad(f"{self.name!r} needs two or more actions (use times=2 for a double click)")
        if not self.rules and not self._outcome:
            raise Bad(f"{self.name!r} has no rules and no outcome, so nothing could fail")
        kinds = {a.kind == "python" for a in self.actions}
        if len(kinds) > 1:
            raise Bad(f"{self.name!r} mixes Python actions with requests or commands; use one sort per scenario")

    @property
    def python(self):
        return self.actions[0].kind == "python"


def scenario(name, url=None, start=None, restart=False):
    return Scenario(name, url, start, restart)


def mark(text):
    """Add a switch point here, with a name for the timeline."""
    op("mark", text)


def watch(obj, name):
    """Add switch points before and after every call of obj.name, such as a fake payment gateway."""
    static = inspect.getattr_static(obj, name)
    fn = getattr(obj, name)
    if inspect.iscoroutinefunction(fn):
        raise Bad(f"watch can't handle async {name!r}")
    inner = static.__func__ if isinstance(static, (staticmethod, classmethod)) else fn

    @functools.wraps(inner)
    def wrapped(*a, **k):
        op("call", f"call {name}()")
        try:
            return inner(*a, **k)
        finally:
            op("call", f"{name}() is back")
    setattr(obj, name, type(static)(wrapped) if isinstance(static, (staticmethod, classmethod)) else wrapped)


def short(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n - 3] + "..."


# ---------------------------------------------------------------- the scheduler

SCHED = None
ROOT = None          # project copy, real path
SCENARIO_FILE = None
_known = {}


def project_path(filename):
    """Path relative to the project if this file is code under test (or the scenario), else None."""
    if filename not in _known:
        rel = None
        if filename == SCENARIO_FILE:
            rel = SCENARIO_FILE
        elif ROOT and filename.startswith(ROOT + os.sep):
            r = os.path.relpath(filename, ROOT)
            if not ({"site-packages", "node_modules"} & set(r.split(os.sep))):
                rel = r
        _known[filename] = rel
    return _known[filename]


def where():
    """Nearest project line on the stack. None inside logging, which holds real locks while it writes."""
    f = sys._getframe(2)
    while f:
        if f.f_globals.get("__name__") == "logging":
            return None
        rel = project_path(f.f_code.co_filename)
        if rel:
            return f"{rel}:{f.f_lineno}"
        f = f.f_back
    return None


class Task:
    def __init__(self, idx, name):
        self.idx, self.name = idx, name
        self.go = _thread.allocate_lock()
        self.go.acquire()
        self.state = "ready"         # ready, blocked, outside (stuck in something we can't see), done
        self.why = self.at = None
        self.blocked_at = self.since = 0
        self.patient = False         # its wait has a time limit
        self.gave_up = False


class Scheduler:
    """Only the task holding the baton runs. Every point is a chance to hand it over."""

    def __init__(self, names, start=0, switches=None, order=None, rng=None, chance=0.0, hang=10.0):
        self.tasks = [Task(i, n) for i, n in enumerate(names)]
        self.switches, self.order, self.rng, self.chance, self.hang = switches or {}, order, rng, chance, hang
        self.first = order[0] if order else start
        self.mu = _thread.allocate_lock()
        self.over = _thread.allocate_lock()
        self.over.acquire()
        self.cur = None
        self.step = self.progress = self.seq = 0
        self.log, self.made, self.ids = [], {}, {}
        self.dead = None
        self.turn, self.streak = None, 0
        self.stalled = False
        self.base = 1

    def me(self):
        return self.ids.get(_thread.get_ident())

    def note(self, t, kind, at, text, step=None):
        self.log.append((t.idx, kind, at, text, step))

    def pick(self, t, ready_only=False):
        if self.order:
            return None
        n = len(self.tasks)
        others = [self.tasks[(t.idx + k) % n] for k in range(1, n)]
        for u in others:
            if u.state == "ready":
                return u
        if not ready_only:
            for u in others:
                if self.can_run(u):
                    return u
        return None

    def can_run(self, u):
        return u.state == "ready" or (u.state == "blocked" and u.blocked_at < self.progress)

    def hand(self, t, u):
        with self.mu:
            self.cur = u
        u.go.release()
        t.go.acquire()

    def enter(self, t):
        """A task that was let go while stuck outside comes back and queues for the baton."""
        with self.mu:
            if t.state != "outside":
                return
            t.state = "ready"
            if self.cur is None:
                self.cur = t
                return
        t.go.acquire()

    def point(self, t, kind, at, text):
        self.enter(t)
        self.step += 1
        self.progress += 1
        n, u = self.step, None
        if not self.order:
            if n in self.switches:
                u = self.tasks[self.switches[n]]
            elif self.rng and self.rng.random() < self.chance:
                u = self.rng.choice([x for x in self.tasks if x is not t])
            if u is not None and (u is t or not self.can_run(u)):
                u = None
            self.streak = self.streak + 1 if self.turn is t else 0
            self.turn = t
            if u is None and self.streak > FAIR:
                self.turn, u = None, self.pick(t, ready_only=True)
                if u:
                    self.hand(t, u)
                    u = None
        if u is not None:
            self.made[n] = (u.idx, kind)
            self.hand(t, u)
        self.note(t, kind, at, text, n)

    def give_way(self, t):
        self.enter(t)
        self.progress += 1
        u = self.pick(t, ready_only=True)
        if u:
            self.hand(t, u)
        return u is not None

    def block(self, t, attempt, why, at, patient):
        """Wait until attempt() works. False means the wait ran out, which happens only when nobody else can move."""
        self.enter(t)
        self.progress += 1
        began, first = time.monotonic(), True
        while True:
            if attempt():
                t.state = "ready"
                self.progress += 1
                return True
            if t.gave_up:
                t.gave_up, t.state = False, "ready"
                return False
            with self.mu:
                if first:
                    self.seq += 1
                    t.since, t.why, t.at, t.patient, first = self.seq, why, at, patient, False
                    self.note(t, "wait", at, f"waits for {why}")
                t.state, t.blocked_at = "blocked", self.progress
                u = self.pick(t)
            if u:
                self.hand(t, u)
                continue
            outside = threading.active_count() > self.base + sum(x.state != "done" for x in self.tasks) or any(x.state == "outside" for x in self.tasks)
            if outside and time.monotonic() - began < self.hang:
                REAL_SLEEP(0.005)
                continue
            waiting = sorted((x for x in self.tasks if x.state == "blocked"), key=lambda x: x.since)
            quitter = next((x for x in waiting if x.patient), None)
            if quitter is None:
                self.dead = [(x.idx, x.why, x.at) for x in waiting]
                self.over.release()
                t.go.acquire()
            quitter.gave_up = True
            if quitter is not t:
                self.hand(t, quitter)

    def finish(self, t):
        self.enter(t)
        with self.mu:
            t.state = "done"
            self.progress += 1
            if all(x.state == "done" for x in self.tasks):
                self.over.release()
                return
            u = self.tasks[self.order[self.order.index(t.idx) + 1]] if self.order else self.pick(t)
            self.cur = u
        if u:
            u.go.release()

    def body(self, t, fn, w, results):
        t.go.acquire()
        self.ids[_thread.get_ident()] = t
        r = Result()
        sys.settrace(tracer)
        try:
            r.value = fn(w)
            r.ok = True
        except BaseException as e:
            r.error = short(f"{type(e).__name__}: {e}" if str(e) else type(e).__name__, 300)
            r.kinds = [c.__name__ for c in type(e).__mro__]
            spots = [f"{project_path(f.filename)}:{f.lineno}" for f in traceback.extract_tb(e.__traceback__) if project_path(f.filename)]
            r.at = spots[-1] if spots else None
            e.__traceback__ = e.__context__ = None
        finally:
            sys.settrace(None)
        if not r.ok:
            gc.collect()
        if inspect.iscoroutine(r.value):
            r.value.close()
            r.ok, r.value, r.error, r.kinds = False, None, "Bad: the action returned a coroutine, so its code never ran", ["Bad"]
        results[t.name] = r
        self.enter(t)
        self.note(t, "end", r.at, f"done: {r!r}")
        self.finish(t)

    def run(self, fns, w):
        results = {}
        self.base = threading.active_count()
        for t, fn in zip(self.tasks, fns):
            threading.Thread(target=self.body, args=(t, fn, w, results), daemon=True).start()
        self.cur = self.tasks[self.first]
        self.cur.go.release()
        seen, since, began = -1, time.monotonic(), time.monotonic()
        while not self.over.acquire(True, 0.05):
            now = time.monotonic()
            if self.progress != seen:
                seen, since = self.progress, now
            if self.step > MAX_STEPS or now - since > self.hang or now - began > self.hang * (1 if self.order else 4):
                return results, "hang"
            if now - since > STALL and not self.order:
                with self.mu:
                    c = self.cur
                    if self.progress == seen and c and c.state == "ready":
                        u = self.pick(c, ready_only=True)
                        if u:
                            c.state, self.cur, self.stalled = "outside", u, True
                            u.go.release()
                            since = now
        return results, "deadlock" if self.dead else None


def op(kind, text):
    """Switch point just before something that touches shared state."""
    t = SCHED and SCHED.me()
    if t:
        at = where()
        if at:
            SCHED.point(t, kind, at, text)


# ---------------------------------------------------------------- switch points in ordinary lines

QUIET = re.compile(r"^(RESUME|NOP|CACHE|LOAD_FAST\w*|STORE_FAST\w*|LOAD_CONST\w*|LOAD_SMALL_INT|RETURN_VALUE|RETURN_CONST|"
                   r"POP_TOP|POP_BLOCK|JUMP\w*|POP_JUMP\w*|NOT_TAKEN|EXTENDED_ARG|PRECALL|PUSH_NULL|TO_BOOL)$")
_studied = {}


def study(code):
    """Lines that touch only local names (no point needed), and offsets halfway through a read-change-write line."""
    if code in _studied:
        return _studied[code]
    lines, line = {}, code.co_firstlineno
    for i in dis.get_instructions(code):
        if sys.version_info >= (3, 13):
            line = i.line_number or line
        elif i.starts_line:
            line = i.starts_line
        lines.setdefault(line, []).append(i)
    quiet = {n for n, ins in lines.items() if all(QUIET.match(i.opname) for i in ins)}
    free = not getattr(sys, "_is_gil_enabled", lambda: True)()
    halves = {}
    for ins in lines.values():
        maths = calls = False
        for i in ins:
            if i.opname.startswith(("BINARY_", "INPLACE_")) and "SUBSCR" not in i.opname and "SLICE" not in i.opname and i.argrepr != "[]":
                maths = True
            elif i.opname.startswith("CALL"):
                calls = True
            elif i.opname in ("STORE_ATTR", "STORE_SUBSCR", "STORE_GLOBAL", "STORE_DEREF") and maths:
                halves[i.offset] = "half" if calls or free or sys.version_info < (3, 10) else "rarehalf"
    _studied[code] = quiet, halves
    return _studied[code]


def tracer(frame, event, arg):
    code = frame.f_code
    rel = project_path(code.co_filename)
    if not rel or rel == SCENARIO_FILE or code.co_name == "<module>":
        return None
    quiet, halves = study(code)
    if halves and not MONITOR:
        frame.f_trace_opcodes = True

    def local(frame, event, arg):
        t = SCHED.me()
        if t is None:
            return None
        if event == "line":
            at = f"{rel}:{frame.f_lineno}"
            if frame.f_lineno in quiet:
                SCHED.enter(t)
                SCHED.note(t, "line", at, "")
            else:
                SCHED.point(t, "line", at, "")
        elif event == "opcode" and frame.f_lasti in halves:
            SCHED.point(t, halves[frame.f_lasti], f"{rel}:{frame.f_lineno}", "")
        return local
    return local


MONITOR = getattr(sys, "monitoring", None)


def watch_halves():
    """From 3.12 on, opcode tracing misses the first call of each function, so use sys.monitoring for it."""
    if not MONITOR:
        return
    tool = next((i for i in (4, 3, 5) if MONITOR.get_tool(i) is None), None)
    if tool is None:
        return
    MONITOR.use_tool_id(tool, "rush-test")

    def hit(code, offset):
        kind = study(code)[1].get(offset)
        if kind is None:
            return MONITOR.DISABLE
        t = SCHED and SCHED.me()
        if t:
            SCHED.point(t, kind, f"{project_path(code.co_filename)}:{line_at(code, offset)}", "")
    MONITOR.register_callback(tool, MONITOR.events.INSTRUCTION, hit)
    todo = [f.__code__ for f in gc.get_objects() if isinstance(f, types.FunctionType)]
    seen = set()
    while todo:
        code = todo.pop()
        if id(code) in seen or not project_path(code.co_filename) or code.co_filename == SCENARIO_FILE:
            continue
        seen.add(id(code))
        todo += [c for c in code.co_consts if isinstance(c, types.CodeType)]
        if study(code)[1]:
            MONITOR.set_local_events(tool, code, MONITOR.events.INSTRUCTION)


def line_at(code, offset):
    return next((n for a, b, n in code.co_lines() if a <= offset < b and n), code.co_firstlineno)


# ---------------------------------------------------------------- switch points in locks

class CoopLock:
    def __init__(self, what="lock"):
        self._real = _thread.allocate_lock()
        at = where()
        self._what = f"{what} from {at}" if at else what

    def acquire(self, blocking=True, timeout=-1):
        t = SCHED and SCHED.me()
        if not t:
            return self._real.acquire(blocking, timeout)
        op("lock", f"take {self._what}")
        if self._real.acquire(False):
            return True
        if not blocking or timeout == 0:
            return False
        return SCHED.block(t, lambda: self._real.acquire(False), self._what, where(), timeout > 0)

    def release(self):
        op("lock", f"release {self._what}")
        self._real.release()
        if SCHED and SCHED.me():
            SCHED.progress += 1

    def locked(self):
        return self._real.locked()

    def _at_fork_reinit(self):
        self._real = _thread.allocate_lock()

    __enter__ = acquire

    def __exit__(self, *a):
        self.release()


class CoopRLock:
    def __init__(self):
        self._lock = CoopLock("rlock")
        self._owner, self._count = None, 0

    def acquire(self, blocking=True, timeout=-1):
        me = _thread.get_ident()
        if self._owner == me:
            self._count += 1
            return True
        if self._lock.acquire(blocking, timeout):
            self._owner, self._count = me, 1
            return True
        return False

    def release(self):
        if self._owner != _thread.get_ident():
            raise RuntimeError("cannot release un-acquired lock")
        self._count -= 1
        if not self._count:
            self._owner = None
            self._lock.release()

    __enter__ = acquire

    def __exit__(self, *a):
        self.release()

    def locked(self):
        return self._lock.locked()

    def _is_owned(self):
        return self._owner == _thread.get_ident()

    def _release_save(self):
        state, self._owner, self._count = (self._owner, self._count), None, 0
        self._lock.release()
        return state

    def _acquire_restore(self, state):
        self._lock.acquire()
        self._owner, self._count = state

    def _at_fork_reinit(self):
        self._lock._at_fork_reinit()
        self._owner, self._count = None, 0


def sleep(seconds):
    t = SCHED and SCHED.me()
    if t and not SCHED.order:
        SCHED.point(t, "sleep", where(), f"sleep({seconds})")
        if SCHED.give_way(t):
            seconds = min(seconds, 0.001)
    REAL_SLEEP(seconds)


# ---------------------------------------------------------------- switch points in sqlite3

def is_locked(e):
    return "is locked" in str(e)


class RushCursor(sqlite3.Cursor):
    def execute(self, sql, *a):
        conn = self.connection
        args = f"  {short(repr(a[0]), 60)}" if a and a[0] else ""
        r = conn._guard(short(sql, 110) + args, lambda: sqlite3.Cursor.execute(self, sql, *a))
        m = re.match(r"\s*pragma\s+busy_timeout\s*=\s*(\d+)", sql, re.I)
        if m:
            conn._patience = int(m.group(1)) / 1000
            sqlite3.Cursor.execute(conn._plain(), "PRAGMA busy_timeout=0")
        conn._used = conn.in_transaction and (conn._used or not re.match(r"\s*begin\b", sql, re.I))
        return r

    def executemany(self, sql, rows):
        rows = list(rows)
        r = self.connection._guard(f"{short(sql, 110)}  ({len(rows)} rows)", lambda: sqlite3.Cursor.executemany(self, sql, rows))
        self.connection._used = self.connection.in_transaction
        return r

    def executescript(self, script):
        conn = self.connection
        before = conn.total_changes, conn.in_transaction
        return conn._guard(f"script: {short(script, 100)}", lambda: sqlite3.Cursor.executescript(self, script),
                           again=lambda: (conn.total_changes, conn.in_transaction) == before)


CONNECT_ARGS = ("timeout", "detect_types", "isolation_level", "check_same_thread", "factory", "cached_statements", "uri")


class RushConnection:
    """Mixed into the connection class. SQLite's own waiting is replaced, so a paused action can't time others out."""
    _patience, _used = 5.0, False

    def __init__(self, database, timeout=5.0, *a, **k):
        k.update(zip(CONNECT_ARGS[1:], a))
        super().__init__(database, timeout=0, **k)
        self._patience = timeout
        with contextlib.suppress(sqlite3.Error):
            sqlite3.Cursor.execute(self._plain(), "PRAGMA synchronous=OFF")

    def _plain(self):
        return sqlite3.Connection.cursor(self, sqlite3.Cursor)

    def cursor(self, factory=RushCursor):
        if isinstance(factory, type) and issubclass(factory, sqlite3.Cursor) and not issubclass(factory, RushCursor):
            factory = type(factory.__name__, (factory, RushCursor), {})
        return super().cursor(factory)

    def execute(self, sql, *a):
        return self.cursor().execute(sql, *a)

    def executemany(self, sql, rows):
        return self.cursor().executemany(sql, rows)

    def executescript(self, script):
        return self.cursor().executescript(script)

    def _guard(self, text, do, again=None, commit=False):
        op("db", text)
        try:
            return self._done(do())
        except sqlite3.OperationalError as e:
            # Inside a transaction that has already read, SQLite refuses at once instead of waiting.
            if not is_locked(e) or self._patience <= 0 or (self._used and not commit) or (again and not again()):
                raise
            box = [e, None]

        def attempt():
            try:
                box[0], box[1] = None, do()
                return True
            except sqlite3.OperationalError as e:
                box[0] = e
                if not is_locked(e) or (again and not again()):
                    return True
                return False
            except BaseException as e:
                box[0] = e
                return True
        t = SCHED and SCHED.me()
        if t:
            SCHED.block(t, attempt, "the database lock", where(), True)
        else:
            end = time.monotonic() + self._patience
            while not attempt() and time.monotonic() < end:
                REAL_SLEEP(0.01)
        error, result = box
        box.clear()          # no reference cycle: the connection must close as soon as the code drops it
        if error:
            try:
                raise error
            finally:
                error = None
        return self._done(result)

    @staticmethod
    def _done(r):
        if SCHED and SCHED.me():
            SCHED.progress += 1
        return r

    def commit(self):
        if self.in_transaction:
            self._guard("COMMIT", super().commit, commit=True)
        self._used = False

    def rollback(self):
        if self.in_transaction:
            self._guard("ROLLBACK", super().rollback, commit=True)
        self._used = False

    def __exit__(self, kind, value, tb):
        if kind is None:
            try:
                self.commit()
            except BaseException:
                self.rollback()
                raise
        else:
            self.rollback()
        return False


def patch_sqlite():
    real = sqlite3.connect
    made = {}

    def connect(*a, **k):
        k.update(zip(CONNECT_ARGS, a[1:]))       # by name: Python 3.13 warns about the rest by position
        a = a[:1]
        base = k.pop("factory", sqlite3.Connection)
        if not (isinstance(base, type) and issubclass(base, sqlite3.Connection)):
            return real(*a, factory=base, **k)
        if base not in made:
            made[base] = type(base.__name__, (RushConnection, base), {})
        return real(*a, factory=made[base], **k)
    sqlite3.connect = sqlite3.dbapi2.connect = connect


# ---------------------------------------------------------------- switch points in files

class Dressed:
    """A real file class with switch points where bytes reach or leave the disk."""
    _name, _closing = "file", False

    def read(self, *a):
        op("file", f"read: {self._name}")
        return super().read(*a)

    def flush(self):
        if not self._closing and not self.closed:
            op("file", f"write out: {self._name}")
        return super().flush()

    def close(self):
        if not self.closed and not self._closing and self.writable():
            op("file", f"write out and close: {self._name}")
        self._closing = True
        return super().close()


FILES = {base: type(base.__name__, (Dressed, base), {}) for base in (io.TextIOWrapper, io.BufferedReader, io.BufferedWriter, io.BufferedRandom)}


def dress(name, file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None):
    if buffering == 0:
        return REAL_OPEN(file, mode, buffering, encoding, errors, newline, closefd, opener)
    if "b" in mode:
        plain = REAL_OPEN(file, mode, buffering, encoding, errors, newline, closefd, opener)
        size = {"buffer_size": buffering} if buffering > 1 else {}
        f = FILES[type(plain)](plain.detach(), **size) if type(plain) in FILES else plain
    else:
        REAL_OPEN(os.devnull, mode.replace("x", "w"), buffering, encoding, errors, newline).close()   # same errors as open()
        inner = REAL_OPEN(file, mode.replace("t", "") + "b", -1 if buffering == 1 else buffering, closefd=closefd, opener=opener)
        f = FILES[io.TextIOWrapper](inner, encoding, errors, newline, line_buffering=buffering == 1)
        f.mode = mode
    if isinstance(f, Dressed):
        f._name = name
    return f


def patch_files():
    def show(p):
        p = os.fspath(p) if isinstance(p, (str, bytes, os.PathLike)) else p
        return os.path.basename(p) if isinstance(p, str) else repr(p)

    def opened(file, mode="r", *a, **k):
        t = SCHED and SCHED.me()
        if not t or isinstance(file, int) or not where():
            return REAL_OPEN(file, mode, *a, **k)
        name = show(file)
        what = "open for reading" if mode[:1] == "r" and "+" not in mode else "empty and open for writing" if "w" in mode else "open for writing"
        op("file", f"{what}: {name}")
        return dress(name, file, mode, *a, **k)
    builtins.open = io.open = opened

    def wrap(name):
        real = getattr(os, name)

        @functools.wraps(real)
        def call(path, *a, **k):
            op("file", f"{name}: {show(path)}" + (f" to {show(a[0])}" if name in ("rename", "replace", "link") and a else ""))
            return real(path, *a, **k)
        setattr(os, name, call)
    for n in ("open", "rename", "replace", "remove", "unlink", "link", "mkdir", "rmdir"):
        wrap(n)

    if fcntl:
        flock = fcntl.flock

        def coop(fd, how):
            t = SCHED and SCHED.me()
            if not t or how & (fcntl.LOCK_NB | fcntl.LOCK_UN):
                op("lock", "unlock file" if how & fcntl.LOCK_UN else "try file lock")
                r = flock(fd, how)
                if t:
                    SCHED.progress += 1
                return r
            op("lock", "take file lock")

            def attempt():
                try:
                    flock(fd, how | fcntl.LOCK_NB)
                    return True
                except BlockingIOError:
                    return False
            if not attempt():
                SCHED.block(t, attempt, "a file lock", where(), False)
        fcntl.flock = coop


def patch_all():
    patch_sqlite()
    patch_files()
    threading.Lock = threading._allocate_lock = CoopLock
    threading.RLock = functools.RLock = CoopRLock
    time.sleep = sleep


# ---------------------------------------------------------------- HTTP and commands

def host_ok(host):
    host = host.lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith((".localhost", ".test"))


class Site:
    def __init__(self, url):
        try:
            u = urlsplit(url)
            port = u.port or 80
        except ValueError as e:
            raise Bad(f"bad url {url!r}: {e}")
        host = u.hostname or ""
        if u.scheme != "http" or not host:
            raise Bad(f"url must look like http://127.0.0.1:8000, not {url!r}")
        if not host_ok(host):
            raise Bad(f"refusing {host!r}. Only localhost, 127.0.0.1, ::1, *.localhost and *.test are allowed, with no override")
        if u.path.strip("/") or u.query:
            raise Bad(f"url must have no path: put it in each request ({url!r})")
        self.host, self.port, self.url = host, port, url
        self.addr = self.resolve()

    def resolve(self):
        if self.host in ("127.0.0.1", "::1"):
            return self.host
        try:
            found = [i[4][0] for i in socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)]
        except OSError:
            found = [] if self.host.endswith(".test") else ["127.0.0.1"]
        for a in found:
            ip = ipaddress.ip_address(a.split("%")[0])
            if not (ip.is_loopback or ip.is_private):
                raise Bad(f"refusing {self.host!r}: it points at {a}, which is not on this machine or a private network")
        if not found:
            raise Bad(f"can't find {self.host!r}")
        for a in found:                       # localhost may offer ::1 when the app listens only on 127.0.0.1
            with contextlib.suppress(OSError):
                socket.create_connection((a, self.port), 2).close()
                return a
        return sorted(found, key=lambda a: ":" in a)[0]

    def up(self):
        self.addr = self.resolve()
        try:
            socket.create_connection((self.addr, self.port), 2).close()
            return True
        except OSError:
            return False

    def connect(self, timeout):
        s = socket.create_connection((self.addr, self.port), timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return s

    def raw(self, method, path, json_=None, data=None, headers=None):
        if not re.match(r"^/[^\s\x00-\x1f]*$", path) or not re.match(r"^[A-Z]+$", method):
            raise Bad(f"bad request: {method} {path!r}. The path starts with / and has no spaces")
        head = {"Host": f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}",
                "Connection": "close", "Accept": "*/*"}
        body = b""
        if json_ is not None:
            body, head["Content-Type"] = json.dumps(json_).encode(), "application/json"
        elif isinstance(data, dict):
            from urllib.parse import urlencode
            body, head["Content-Type"] = urlencode(data).encode(), "application/x-www-form-urlencoded"
        elif data is not None:
            body = data.encode() if isinstance(data, str) else data
        if body or method in ("POST", "PUT", "PATCH"):
            head["Content-Length"] = str(len(body))
        head.update(headers or {})
        if any(re.search(r"[\r\n]", f"{k}{v}") for k, v in head.items()):
            raise Bad("a header contains a line break")
        return (f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in head.items()) + "\r\n").encode() + body


def answer(sock, method):
    r = http.client.HTTPResponse(sock, method=method)
    r.begin()
    text = r.read().decode("utf-8", "replace")
    return Result(ok=r.status < 400, value=r.status, status=r.status, text=text)


GATE = "import os,sys\nr,g=int(sys.argv[1]),int(sys.argv[2])\nos.write(r,b'.')\nif not os.read(g,1): os._exit(126)\nos.close(r);os.close(g)\n" \
       "try: os.execvp(sys.argv[3],sys.argv[3:])\nexcept OSError as e: os.write(2,('cannot run '+str(e)).encode());os._exit(127)\n"


def fire(actions, w, together, hang):
    """Run requests and commands. Together: get each one to its last step, then release them all at once."""
    if not together:
        out, spans = {}, {}
        for a in actions:
            r, s = fire([a], w, True, hang)
            out.update(r)
            spans.update(s)
        return out, spans
    raws = {a.name: a.what[1](w) for a in actions if a.kind == "http"}
    gate = threading.Barrier(len(actions) + 1)
    ready_r, ready_w = os.pipe()
    go_r, go_w = os.pipe()
    out, spans, t0 = {}, {}, [0.0]
    ready = {a.name: with_settings(a.what) for a in actions if a.kind == "command"}
    procs = {a.name: Safety.start([sys.executable, "-I", "-c", GATE, str(ready_w), str(go_r), *ready[a.name][0]], ROOT, ready[a.name][1],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, pass_fds=(ready_w, go_r))
             for a in actions if a.kind == "command"}
    os.close(go_r)
    if procs:
        list_groups()

    def work(a):
        r, sock = Result(), None
        try:
            if a.kind == "http":
                sock = w.site.connect(hang)
                sock.sendall(raws[a.name][:-1])     # hold back the last byte, so the app can start on none of them yet
            gate.wait(60)
            if a.kind == "http":
                sock.sendall(raws[a.name][-1:])
                r = answer(sock, a.what[0])
            else:
                p = procs[a.name]
                text = p.communicate(timeout=hang)[0].decode("utf-8", "replace")
                r = Result(ok=p.returncode == 0, value=p.returncode, code=p.returncode, text=text)
                if p.returncode == 127 and text.startswith("cannot run"):
                    r.error = "Bad: " + text
        except (socket.timeout, subprocess.TimeoutExpired):
            r.error = f"NoAnswer: nothing back in {hang:g} s"
        except (OSError, http.client.HTTPException) as e:
            r.error = short(f"{type(e).__name__}: {e}", 200)
            gate.abort() if t0[0] == 0 else None
        except threading.BrokenBarrierError:
            r.error = "Bad: another action could not get ready"
        finally:
            if sock:
                sock.close()
            if a.name in procs:
                if procs[a.name].poll() is None:
                    Safety.stop(procs[a.name])
                    procs[a.name].communicate()
                Safety.stop(procs[a.name])
            if not r.ok:
                hear(f"{r.error} {r.text}")
        out[a.name], spans[a.name] = r, time.monotonic()
    threads = [threading.Thread(target=work, args=(a,), daemon=True) for a in actions]
    for t in threads:
        t.start()
    waiting, end = len(procs), time.monotonic() + 60
    while waiting and time.monotonic() < end:
        if select.select([ready_r], [], [], 1)[0]:
            waiting -= len(os.read(ready_r, waiting))
    with contextlib.suppress(threading.BrokenBarrierError):
        t0[0] = time.monotonic()
        gate.wait(60)
        t0[0] = time.monotonic()
    if procs:       # on a Mac, even writing nothing to a pipe that nobody reads is an error
        with contextlib.suppress(BrokenPipeError):      # every command has already ended
            os.write(go_w, b"." * len(procs))
    os.close(go_w)
    for t in threads:
        t.join()
    os.close(ready_r)
    os.close(ready_w)
    return out, {k: max(0.0, v - t0[0]) for k, v in spans.items()}


APPS = {}         # url: (start command, process)


def list_groups():
    """Apps and commands run in their own process groups. The outer process reads this list to stop them if this one dies."""
    note = Path(os.environ["RUSH_NOTE"])
    note.with_name("groups.new").write_text(" ".join(str(p.pid) for p in list(Safety.running)))
    os.replace(str(note.with_name("groups.new")), str(note.with_name("groups")))


def hear(text):
    """Keep what failing code said, so the outer process can tell whether a left-out variable explains it."""
    with REAL_OPEN(str(Path(os.environ["RUSH_NOTE"]).with_name("heard")), "a", encoding="utf-8", errors="replace") as f:
        f.write(text[-20000:] + "\n")


def stop_app(url):
    p = APPS[url][1]
    with contextlib.suppress(OSError):
        os.killpg(p.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(5)
    Safety.stop(p)
    p.log.seek(0)
    hear(p.log.read().decode("utf-8", "replace"))
    del APPS[url]
    list_groups()


def with_settings(cmd):
    """PORT=3000 node app.js, as in a shell: the command without its leading NAME=VALUE words, and the environment with them."""
    argv, env = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd], dict(os.environ)
    while argv and re.match(r"[A-Za-z_]\w*=", argv[0]):
        name, value = argv.pop(0).split("=", 1)
        env[name] = value
    if not argv:
        raise Bad(f"no program to run in {cmd!r}")
    return argv, env


def start_app(s, fresh=False):
    if s.start and s.site.url in APPS and (fresh or APPS[s.site.url][0] != s.start):
        stop_app(s.site.url)
        end = time.monotonic() + 10
        while s.site.up() and time.monotonic() < end:
            REAL_SLEEP(0.05)
    if not s.start or s.site.url in APPS:
        if s.site and not s.site.up():
            raise Bad(f"nothing answers at {s.site.url}. Start the app, or give scenario(..., start=\"command\")")
        return
    if s.site.up():
        raise Bad(f"something already listens at {s.site.url}, so start= would test the wrong app. Stop it or pick another port")
    log = tempfile.TemporaryFile()
    argv, env = with_settings(s.start)
    try:
        p = Safety.start(argv, ROOT, {"PYTHONUNBUFFERED": "1", **env}, stdout=log, stderr=log)
    except OSError as e:
        raise Bad(f"can't start the app: {e}")
    p.log = log
    APPS[s.site.url] = s.start, p
    list_groups()
    end = time.monotonic() + 60
    while not s.site.up():
        if p.poll() is not None or time.monotonic() > end:
            log.seek(0)
            why = f"stopped with exit {p.returncode}" if p.poll() is not None else "did not answer in 60 s"
            stop_app(s.site.url)
            raise Bad(f"the app {why}\n{log.read().decode('utf-8', 'replace')[-1500:]}")
        REAL_SLEEP(0.1)


# ---------------------------------------------------------------- one run

def judge(s, w, results):
    """Rules broken and the outcome, after every action has ended."""
    ordered = {a.name: results[a.name] for a in s.actions}
    if not s.python:       # copies of one request are the same person clicking, so which copy won means nothing
        for fam in {a.family for a in s.actions}:
            names = [a.name for a in s.actions if a.family == fam]
            for n, r in zip(names, sorted((ordered[n] for n in names), key=lambda r: (not r.ok, repr(r)))):
                ordered[n] = r
    broken = []
    for name, fn in s.rules:
        try:
            v = fn(w, ordered)
        except AssertionError as e:
            broken.append([name, short(e, 300) or "assert failed", False])
            continue
        except Bad:
            raise
        except Exception as e:
            broken.append([name, f"the rule itself raised {type(e).__name__}: {short(e, 200)}", True])
            continue
        if v is None and not any("assert" in n for n in fn.__code__.co_names) and \
                not any(i.opname in ("LOAD_ASSERTION_ERROR", "RAISE_VARARGS") or i.argrepr == "AssertionError" for i in dis.get_instructions(fn)):
            raise Bad(f"rule {name!r} returns nothing and asserts nothing, so it can never fail. Add return or assert")
        if v is not None and not v:
            broken.append([name, "", False])
    outcome = None
    if s._outcome:
        try:
            outcome = json.dumps(s._outcome(w, ordered), sort_keys=True, default=repr)
        except Exception as e:
            raise Bad(f"outcome raised {type(e).__name__}: {short(e, 200)}")
    return broken, outcome


def new_world(s, hang):
    w = World(dir=Path(os.path.realpath(tempfile.mkdtemp(prefix="rush-", dir=os.environ["RUSH_TMP"]))), site=s.site, hang=hang)
    if s._setup:
        try:
            s._setup(w)
        except Bad:
            raise
        except Exception as e:
            tb = traceback.extract_tb(e.__traceback__)[-1]
            raise Bad(f"setup raised {type(e).__name__}: {short(e, 300)} ({os.path.basename(tb.filename)}:{tb.lineno})")
    return w


def problems(s, results):
    out = {}
    for a in s.actions:
        r = results.get(a.name)
        if r is None or r.ok:
            continue
        if a.kind == "python":
            fine = {t.__name__ if isinstance(t, type) else str(t) for t in a.allow} & set(getattr(r, "kinds", ()))
        else:
            fine = (r.status if a.kind == "http" else r.code) in a.allow
        if not fine:
            out[a.name] = [r.problem(), r.error or repr(r), r.at]
    return out


def python_run(s, opts, **plan):
    """One schedule in a forked child: module globals, open files and stuck threads can't leak into the next one."""
    global SCHED
    r, wr = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            if not opts.output:
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, 1)
                os.dup2(null, 2)
            threading._active_limbo_lock = _thread.RLock()     # rebuilt at fork with our own class
            try:
                w = new_world(s, opts.hang)
                SCHED = Scheduler([a.name for a in s.actions], hang=opts.hang, **plan)
                results, stuck = SCHED.run([a.what for a in s.actions], w)
                sched = SCHED
                d = {"log": sched.log[-4000:] if stuck == "hang" else sched.log, "made": sched.made, "stalled": sched.stalled, "stuck": stuck,
                     "dead": sched.dead, "broken": [], "outcome": None, "first": sched.first, "bad": None,
                     "problems": problems(s, results), "results": {k: repr(v) for k, v in results.items()}}
                if not stuck:
                    d["broken"], d["outcome"] = judge(s, w, results)
            except Bad as e:
                d = {"bad": str(e)}
            except BaseException as e:
                d = {"bad": f"{type(e).__name__}: {e}\n{traceback.format_exc()[-800:]}"}
            data = json.dumps(d).encode()
            while data:
                data = data[os.write(wr, data):]
        finally:
            os._exit(0)
    os.close(wr)
    data, end = b"", time.monotonic() + 6 * opts.hang + 30
    while True:
        left = end - time.monotonic()
        if left <= 0 or not select.select([r], [], [], left)[0]:
            break
        chunk = os.read(r, 1 << 20)
        if not chunk:
            break
        data += chunk
    os.close(r)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    for d in Path(os.environ["RUSH_TMP"]).glob("rush-*"):
        shutil.rmtree(d, ignore_errors=True)
    if not data:
        raise Bad("a run ended without an answer: the code killed its own process, or setup or a rule never returned")
    d = json.loads(data.decode())
    if d["bad"]:
        raise Bad(d["bad"])
    d["made"] = {int(k): v for k, v in d["made"].items()}
    return d


def live_run(s, opts, order=None):
    if s.restart:
        start_app(s, fresh=True)
    w = new_world(s, opts.hang)
    acts = [s.actions[i] for i in order] if order else s.actions
    results, spans = fire(acts, w, order is None, opts.hang)
    for n, r in results.items():
        if r.error and r.error.startswith("Bad: "):
            raise Bad(f"{n}: {r.error[5:]}")
    broken, outcome = judge(s, w, results)
    shutil.rmtree(w.dir, ignore_errors=True)
    return {"stuck": None, "broken": broken, "outcome": outcome, "problems": problems(s, results),
            "results": {k: repr(v) for k, v in results.items()}, "spans": spans, "all_failed": not any(r.ok for r in results.values())}


# ---------------------------------------------------------------- one at a time

def orders(s):
    n = len(s.actions)
    if s.python:
        return list(itertools.permutations(range(n))) if n <= 5 else None
    fams = [a.family for a in s.actions]
    seen, out = set(), []
    if n > 8 and len(set(fams)) > 1:
        return None
    for p in itertools.permutations(range(n)) if len(set(fams)) > 1 else [tuple(range(n))]:
        key = tuple(fams[i] for i in p)
        if key not in seen:
            seen.add(key)
            out.append(p)
        if len(out) > 60:
            return None
    return out


def leftovers(s):
    """What to check first when no request got through."""
    if s.python or s.restart:
        return ""
    return ("\n  Every action failed. First suspect state left over from an earlier round, such as an item already sold or a user already signed up:"
            "\n  make setup reset it, or use new ids each round" + (", or give scenario(..., restart=True) to start the app afresh every round" if s.site else ""))


def serial(s, opts, say):
    """Every order, twice. Rules must hold here, or a later failure would say nothing about overlap."""
    todo = orders(s)
    everything = todo is not None
    if not everything:
        n = len(s.actions)
        todo = [tuple((i + k) % n for i in range(n)) for k in range(min(n, 8))]
    allowed, errors, ok, logs = {}, collections.defaultdict(set), collections.defaultdict(int), []
    held = waits = 0
    for p in todo:
        names = ", then ".join(s.actions[i].name for i in p[:4]) + (" ..." if len(p) > 4 else "")
        once = lambda: python_run(s, opts, order=list(p)) if s.python else live_run(s, opts, p)
        a = once()
        if a["stuck"]:
            waits += 1
            continue
        runs = a, b = a, once()
        if b["stuck"]:
            raise Bad("the same order finished once and got stuck once, so runs can't be compared")
        for d in runs:
            if d["broken"]:
                rule, why, _ = d["broken"][0]
                raise Bad(f"NOT A RACE: rule {rule!r} fails with no overlap at all" + (", though the same order held a moment ago" if d is b else "") + (f": {why}" if why else "") + f"\n  order: {names}\n  results: "
                          + "; ".join(f"{k} {v}" for k, v in d["results"].items()) 
                          + (leftovers(s) + "\n  If state is clean, fix" if d.get("all_failed") and leftovers(s) else "\n  Fix") + " the rule, the setup or this plain bug first")
        if a["outcome"] != b["outcome"]:
            raise Bad(f"the outcome changes between two identical runs, so it can't be compared: {short(a['outcome'], 150)} and {short(b['outcome'], 150)}\n"
                      "  Leave out ids, times and random values, and make setup reset everything")
        held += 1
        allowed.setdefault(a["outcome"], names)
        logs.append(a)
        for i in p:
            act = s.actions[i]
            if act.name in a["problems"]:
                errors[act.family].add(a["problems"][act.name][0])
            else:
                ok[act.family] += 1
    if not held:
        raise Bad("no one-at-a-time order finishes: an action never ends on its own, or each waits for the other. If it is only slow, raise --hang")
    for act in s.actions:
        if not ok[act.family]:
            seen = [d["problems"][act.name][1] for d in logs if act.name in d["problems"]]
            raise Bad(f"{act.name!r} fails in every one-at-a-time order, so it tests nothing: {seen[0]}{leftovers(s) if all(d.get('all_failed') for d in logs) else ''}\n  If that is the right answer, list it in allow=")
    if not s.python and all(d["all_failed"] for d in logs):
        raise Bad("no action succeeds in any order, even one at a time, so nothing was tested. allow= is for the loser, not for all" + leftovers(s))
    return allowed if everything and s._outcome and not waits else None, errors, held, waits, everything


# ---------------------------------------------------------------- looking for trouble

def faults(s, d, allowed, errors):
    """What is wrong with this run, as {key: (label, headline)}."""
    out = {}
    if d["stuck"] == "deadlock":
        who = "; ".join(f"{s.actions[i].name} waits for {why}" + (f" at {at}" if at else "") for i, why, at in d["dead"])
        out["deadlock"] = ("DEADLOCK", f"nobody can go on: {who}")
        return out
    if d["stuck"]:
        out["hang"] = ("CHECK THIS", "no answer: the actions did not finish")
        return out
    for rule, why, raised in d["broken"]:
        out["rule " + rule] = ("CHECK THIS" if raised else "RACE", f"rule broken: {rule}" + (f": {why}" if why else ""))
    fam = {a.name: a.family for a in s.actions}
    fresh = {n: p for n, p in d["problems"].items() if p[0] not in errors[fam[n]]}
    if allowed is not None and not fresh and not d["broken"] and d["outcome"] not in allowed:       # one fault, one report
        lines = "".join(f"\n      allowed: {short(o, 200)}   ({n})" for o, n in list(allowed.items())[:6])
        out["outcome"] = ("RACE", f"this end state can't happen one at a time\n      got:     {short(d['outcome'], 200)}{lines}")
    for name, (kind, text, at) in fresh.items():
        label = "NO ANSWER" if kind == "NoAnswer" else "CHECK THIS"
        tail = "Possible deadlock" if kind == "NoAnswer" else "Does the user see a clean message, or should this be retried?"
        out[f"error {at or fam[name]} {kind}"] = (label, f"only when they overlap, {name} ends with {text}" + (f" at {at}" if at else "") + f". {tail}")
    return out


RANK = {"db": 0, "file": 0, "lock": 0, "mark": 0, "call": 0, "sleep": 0, "line": 1, "half": 2, "rarehalf": 3}


def spell(first, switches):
    return ",".join([str(first + 1)] + [f"{k}:{v + 1}" for k, v in sorted(switches.items())])


def unspell(text, n):
    try:
        first, *rest = text.split(",")
        sw = {int(k): int(v) - 1 for k, v in (x.split(":") for x in rest)}
        first = int(first) - 1
        if not all(0 <= x < n for x in [first, *sw.values()]):
            raise ValueError
    except ValueError:
        raise Bad(f"bad schedule {text!r}: expected something like 1,14:2")
    return first, sw


THINNED = False


def next_switches(d, first, sw, n):
    """Schedules with one more switch than this one, after its last switch. Repeats in loops are thinned out."""
    global THINNED
    last, count, out = max(sw, default=0), collections.Counter(), []
    spots = [(i, kind, at, text, step) for i, kind, at, text, step in d["log"] if step and step > last]
    total = collections.Counter((i, k, at, x) for i, k, at, x, _ in spots)
    for i, kind, at, text, step in spots:
        key = (i, kind, at, text)
        count[key] += 1
        if 2 < count[key] < total[key]:
            THINNED = True
            continue
        for j in range(n):
            if j != i:
                out.append((RANK.get(kind, 1), first, {**sw, step: j}))
    return out


def explore(s, opts, allowed, errors, say):
    n, budget, rng = len(s.actions), opts.schedules, random.Random(opts.seed)
    found, tried, by = {}, set(), collections.Counter()
    global THINNED
    THINNED = False
    points, seen_lines, end = collections.Counter(), set(), time.monotonic() + opts.seconds
    notes, stuck, stop_at = [], 0, None

    def one(first, sw, how, **k):
        nonlocal stuck, stop_at
        d = python_run(s, opts, start=first, switches=sw, **k)
        made = {step: u for step, (u, _) in d["made"].items()}
        key = spell(first, made)
        if key in tried:
            return d
        tried.add(key)
        by[how] += 1
        stuck += d["stuck"] == "hang"
        if d["stalled"] and "stalled" not in notes:
            notes.append("stalled")
        for name, (label, text) in faults(s, d, allowed, errors).items():
            rare = any(kind == "rarehalf" for _, kind in d["made"].values())
            f = found.setdefault(name, {"count": 0, "best": None})
            f["count"] += 1
            score = (rare, len(made), first)
            if f["best"] is None or score < f["best"][0]:
                f["best"] = (score, first, made, label, text, d)
            if stop_at is None and not opts.all and label in ("RACE", "DEADLOCK") and not rare:
                if name in faults(s, python_run(s, opts, start=first, switches=made), allowed, errors):
                    stop_at = len(tried) + GRACE
        return d

    def more():
        return time.monotonic() < end and stuck < 3 and (stop_at is None or len(tried) < stop_at)

    level, base = [], []
    for first in range(n):
        d = one(first, {}, "0")
        base.append(d)
        for i, kind, at, _, step in d["log"]:
            if step and first == 0:
                points["code line" if kind in ("line", "half", "rarehalf") else {"db": "database", "call": "marked call"}.get(kind, kind)] += 1
            if at and kind in ("line", "half", "rarehalf"):
                seen_lines.add(at.rsplit(":", 1)[0])
        level += next_switches(d, first, {}, n)
    if not points:
        raise Bad("found no switch points: the actions run no project code, database, file or lock operation. Is the code inside this folder?")
    skipped = False
    for switches, share in ((1, .6), (2, .85)):
        rng.shuffle(level)
        level.sort(key=lambda x: x[0])
        after, done = [], 0
        for rank, first, sw in level:
            if sum(by.values()) >= budget * share or not more():
                break
            done += 1
            d = one(first, sw, str(switches))
            if switches == 1:
                after += [(rank + r, f, x) for r, f, x in next_switches(d, first, {k: u for k, (u, _) in d["made"].items()}, n)] if d["made"] else []
        if done < len(level):
            skipped = True
        level = after
    misses = repeats = 0
    while len(tried) < budget and misses < 12 and repeats < 60 and more():
        before = len(tried)
        one(rng.randrange(n), {}, "random", rng=random.Random(rng.random()), chance=rng.choice([.03, .1, .3]))
        new = len(tried) > before
        misses, repeats = 0 if new else misses + 1, repeats + (not new)
    why = None
    if stuck >= 3:
        why = "three schedules did not finish"
    elif time.monotonic() >= end:
        why = f"{opts.seconds:g} s used up (raise with --seconds)"
    elif len(tried) < budget and stop_at is not None and len(tried) >= stop_at:
        why = "a failure was confirmed. Fix it and run again, or use --all to keep looking"
    elif len(tried) < budget:
        why = "hardly any new schedules left; the random ones kept repeating earlier ones"
    if why:
        notes.append(f"stopped at {len(tried)} of {budget} schedules: {why}")
    return found, by, points, seen_lines, notes, skipped or THINNED


def settle(s, opts, f, name, allowed, errors):
    """Drop switches that aren't needed, then run it once more to see that it repeats."""
    _, first, sw, label, text, d = f["best"]
    if d["stuck"] != "hang":
        changed = True
        while changed and len(sw) > 1:
            changed = False
            for k in sorted(sw):
                less = {a: b for a, b in sw.items() if a != k}
                e = python_run(s, opts, start=first, switches=less)
                got = faults(s, e, allowed, errors)
                if name in got and len(e["made"]) < len(sw):
                    sw, d, (label, text), changed = {a: b for a, (b, _) in e["made"].items()}, e, got[name], True
                    break
        rare = any(kind == "rarehalf" for _, kind in d["made"].values())
    again = name in faults(s, python_run(s, opts, start=first, switches=sw), allowed, errors)
    if not again and label != "CHECK THIS":
        label = "CHECK THIS"
    if rare and label == "RACE":
        label = "CHECK THIS"
    return label, text, first, sw, d, again, rare


def source(at):
    path, _, line = at.rpartition(":")
    full = path if path == SCENARIO_FILE else os.path.join(ROOT, path)
    return linecache.getline(full, int(line)).strip()


PLUMBING = re.compile(r"^(with|try|else|finally|yield|import|from|pass)\b|\bconnect\(|^return \w*$|\.close\(\)$|\.(row_factory|isolation_level|text_factory) = "
                      r"|^\w+ = \w*(conn|cursor|session)\w*\(\)|\.cursor\(\)$", re.I)


def timeline(s, d):
    """Rows that explain the failure. Plumbing lines go, and so does a line whose SQL, file or lock step is shown."""
    busy, rows = any(e[1] in RANK and RANK[e[1]] == 0 for e in d["log"]), []
    log, after, follows = d["log"], {}, [None] * len(d["log"])
    for k in range(len(log) - 1, -1, -1):
        follows[k], after[log[k][0]] = after.get(log[k][0]), log[k]
    for k, (i, kind, at, text, _) in enumerate(log):
        nxt = follows[k]
        prev = log[k - 1] if k else None
        if kind in ("half", "rarehalf") and prev and prev[0] == i:
            continue
        if kind == "line" and (nxt and nxt[2] == at and nxt[1] not in ("end", "half", "rarehalf") or busy and PLUMBING.search(source(at))):
            continue
        if kind in ("line", "half", "rarehalf"):
            text = ("second half of: " if kind != "line" else "") + source(at)
        rows.append((i, kind, at, text))
    parts = [list(g) for _, g in itertools.groupby(rows, key=lambda r: r[0])]
    if len(parts) > 14:
        parts = parts[:7] + [None] + parts[-7:]
    names = [short(a.name, 24) for a in s.actions]
    wide, spot = max(map(len, names)), min(34, max(len(r[2] or "") for r in rows))
    out = []
    for part in parts:
        if part is None:
            out.append("... more switches ...")
            continue
        keep = [r for k, r in enumerate(part) if r[1] not in ("line",) or k < 2 or k >= len(part) - 3]
        if len(keep) > 14:
            keep = keep[:6] + keep[-8:]
        left = set(map(id, keep))
        gap = False
        for r in part:
            if id(r) not in left:
                gap = True
                continue
            if gap:
                out.append(f"{'':{wide}}  ...")
                gap = False
            out.append(f"{names[r[0]]:{wide}}  {r[2] or '':{spot}}  {short(r[3], 130)}")
        out.append("-" * (wide + 2))
    return out[:-1] if out and set(out[-1]) == {"-"} else out


# ---------------------------------------------------------------- per scenario

def check_python(s, opts, say):
    allowed, errors, held, waits, everything = serial(s, opts, say)
    found, by, points, files, notes, skipped = explore(s, opts, allowed, errors, say)
    total = sum(by.values())
    say(f"  one at a time: {held} order{'' if held == 1 else 's'}, rules hold in all" + (f"; {waits} more can't finish, because one action waits for another" if waits else "")
        + ("" if everything else " (not every order: more than 5 actions)"))
    say("  switch points: " + ", ".join(f"{v} {k}" for k, v in points.most_common()) + (f" in {', '.join(sorted(files)[:5])}" if files else ""))
    say(f"  tried {total} schedules: {by['0']} with no forced switch, {by['1']} with one, {by['2']} with two, {by['random']} random (seed {opts.seed})")
    if s._outcome and allowed is None:
        say("  end states were NOT compared with one-at-a-time orders; only the rules were checked")
    if not files:
        say("  no lines of project code ran, only the scenario file and library calls")
    if "stalled" in notes:
        say("  some waits were outside this script's control, so parts of the order depended on timing")
    for note in notes:
        if note.startswith("stopped"):
            say("  " + note)
    skipped_ends(s, allowed, found, say)
    told = set()
    for name in sorted(found, key=lambda k: found[k]["best"][0]):
        if name in told:
            continue
        label, text, first, sw, d, again, rare = settle(s, opts, found[name], name, allowed, errors)
        together = {name: (label, text)}
        for other, (kind, words) in faults(s, d, allowed, errors).items():
            if other not in told and other != name and (not rare or other not in found or found[other]["best"][0][0]):
                together[other] = ("CHECK THIS" if rare or not again else kind, words)
        told |= set(together)
        say("")
        for other, (kind, words) in sorted(together.items(), key=lambda x: x[1][0] == "CHECK THIS"):
            say(f"  {kind}  {words}\n    in {found[other]['count'] if other in found else 1} of {total} schedules")
        if len(together) > 1:
            say(f"    {'Both' if len(together) == 2 else 'All'} of these happen in the schedule below.")
        say(f"    this one has {len(sw)} forced switch{'' if len(sw) == 1 else 'es'}"
            + ("" if again else "; it did NOT repeat when run again, so time or randomness plays a part"))
        if rare:
            say("    It needs a switch in the middle of one simple line. Standard Python rarely or never switches there; free-threaded Python does.")
        for row in timeline(s, d):
            say("      " + row)
        say(f"    replay: --only {shlex.quote(s.name)} --replay {spell(first, sw)}")
    if not found and not files:
        raise Bad("nothing of the project was tested. Call the project's own code in the actions")
    if not found:
        say(f"  HELD in {total} schedules" + ("" if skipped else ", including every way to place one or two switches at those points")
            + ". No failure found isn't proof." + QUICK * opts.quick)
    return bool(found)


QUICK = " This was a quick look; do a full run before you rely on it."


def skipped_ends(s, allowed, found, say):
    if s._outcome and allowed is not None and any(not k.startswith("outcome") for k in found):
        say("  end states were not compared in runs where a rule had already failed or a new error came up")


def check_live(s, opts, say):
    start_app(s)
    allowed, errors, held, _, everything = serial(s, opts, say)
    say(f"  one at a time: {held} order{'' if held == 1 else 's'}, rules hold in all" + ("" if everything else " (not every order: too many)"))
    if s._outcome and allowed is None:
        say("  end states were NOT compared with one-at-a-time orders; only the rules were checked")
    found, end, rounds = {}, time.monotonic() + opts.seconds, 0
    slow = 0
    for rounds in range(1, opts.rounds + 1):
        d = live_run(s, opts)
        got = faults(s, d, allowed, errors)
        for name, (label, text) in got.items():
            f = found.setdefault(name, [0, rounds, label, text, d, got])
            f[0] += 1
            if len(got) > len(f[5]):
                f[1:] = [rounds, label, text, d, got]
            slow += label == "NO ANSWER"
        sure = max((f[0] for f in found.values() if f[2] == "RACE"), default=0)
        why = "three rounds got no answer" if slow >= 3 else f"{opts.seconds:g} s used up (raise with --seconds)" if time.monotonic() > end else \
            "a failure came up in three rounds. Fix it and run again, or use --all to keep looking" if sure >= 3 and not opts.all else None
        if why:
            if rounds < opts.rounds:
                say(f"  stopped at {rounds} of {opts.rounds} rounds: {why}")
            break
    say(f"  tried {rounds} rounds of {len(s.actions)} released together")
    skipped_ends(s, allowed, found, say)
    told = set()
    for name, (_, at, _, _, d, got) in sorted(found.items(), key=lambda x: -len(x[1][5])):
        if name in told:
            continue
        say("")
        for other, (label, text) in got.items():
            if other not in told:
                say(f"  {label}  {text}\n    in {found[other][0]} of {rounds} rounds")
        told |= set(got)
        say(f"    Round {at}, by time of answer:")
        for n, t in sorted(d["spans"].items(), key=lambda x: x[1])[:20]:
            say(f"      {t * 1000:7.1f} ms  {short(n, 30)}  {d['results'][n]}")
    if not found:
        say(f"  HELD in {rounds} rounds. No failure found isn't proof: timing was left to chance, and a narrow gap can be missed." + QUICK * opts.quick)
    return bool(found)


def load(path):
    global SCENARIO_FILE
    SCENARIO_FILE = path
    sys.modules["rush"] = sys.modules["__main__"]
    m = types.ModuleType("rush_scenarios")
    m.__file__ = path
    sys.modules["rush_scenarios"] = m
    try:
        exec(compile(Path(path).read_text(encoding="utf-8"), path, "exec"), m.__dict__)
    except Bad:
        raise
    except BaseException as e:
        raise Bad(f"the scenario file failed: {type(e).__name__}: {e}{python_hint(f'{type(e).__name__}: {e}', sys.executable)}\n{traceback.format_exc()[-1200:]}")
    if not SCENARIOS:
        raise Bad("the scenario file defines no scenario")


def inner(opts):
    global ROOT
    warnings.filterwarnings("ignore", category=DeprecationWarning, message=".*fork.*")
    ROOT = os.path.realpath(os.getcwd())
    say = lambda t: print(t, flush=True)
    code = 0
    sys.path[:] = [ROOT, os.path.join(ROOT, "src")] + [p for p in sys.path if p != os.path.dirname(SELF)]
    patch_all()
    try:
        load(opts.scenarios)
        for s in SCENARIOS:
            s.check()
        random.seed(opts.seed)
        watch_halves()
        gc.collect()
        gc.freeze()
        chosen = [s for s in SCENARIOS if opts.only in (None, s.name)]
        if not chosen:
            raise Bad(f"no scenario called {opts.only!r}. There are: {', '.join(s.name for s in SCENARIOS)}")
        if opts.replay:
            if len(chosen) != 1 or not chosen[0].python:
                raise Bad("--replay needs --only with the name of one Python scenario")
            return replay(chosen[0], opts, say)
        broke, unsure = 0, 0
        for s in chosen:
            say(f"\n{s.name}")
            try:
                broke += (check_python if s.python else check_live)(s, opts, say)
            except Bad as e:
                unsure += 1
                say(f"  COULD NOT CHECK: {e}")
        say(f"\n{len(chosen)} scenario{'' if len(chosen) == 1 else 's'}: {broke} with a problem, {unsure} could not be checked, {len(chosen) - broke - unsure} held")
        code = 1 if broke else 2 if unsure else 0
    except Bad as e:
        say(f"COULD NOT CHECK: {e}")
        code = 2
    return code


def replay(s, opts, say):
    allowed, errors, *_ = serial(s, opts, say)
    first, sw = unspell(opts.replay, len(s.actions))
    d = python_run(s, opts, start=first, switches=sw)
    got = faults(s, d, allowed, errors)
    say(f"\n{s.name}, schedule {opts.replay}")
    for label, text in got.values():
        say(f"  {label}  {text}")
    for row in timeline(s, d):
        say("      " + row)
    if len(d["made"]) < len(sw):
        say(f"  only {len(d['made'])} of {len(sw)} switches could be made: the code or scenario has changed since")
    if not got:
        say("  This one schedule held. After a code change its switches land in other places, so run everything again.")
    return 1 if got else 0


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


# ---------------------------------------------------------------- outer process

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


def stop_groups(note):
    """Kill the process groups that the inner process started."""
    groups = note.with_name("groups")
    for pid in groups.read_text().split() if groups.exists() else []:
        with contextlib.suppress(OSError):
            os.killpg(int(pid), signal.SIGKILL)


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


def bad(message):
    raise Bad(message)


def echo(source, heard):
    for chunk in iter(lambda: os.read(source.fileno(), 65536), b""):
        heard.append(chunk)
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()


def outer(opts, argv):
    path = Path(opts.scenarios)
    if not path.is_file():
        print(f"COULD NOT CHECK: no such file: {path}")
        return 2
    try:
        switch_python(opts.python, Path.cwd(), bad)
        safe = Safety(".", opts, fail=bad)
        with safe.temp("rushtest-") as tmp:
            return watched(safe, opts, argv, path.resolve(), tmp)
    except Exception as e:  # a crash here must not look like a race
        print(f"COULD NOT CHECK: {short(e, 900)}")
        return 2


def watched(safe, opts, argv, path, tmp):
    copy, work, note = tmp / "project", tmp / "work", tmp / "verdict"
    files = safe.survey()
    safe.check_size([(files, 1)])
    safe.copy(copy, files)
    name = str(bring(safe, copy, path).relative_to(copy)) if safe.under(str(path), safe.root) else str(path)
    work.mkdir()
    env = safe.env(copy, RUSH_TMP=str(work), RUSH_NOTE=str(note), PYTHONHASHSEED="0", OBJC_DISABLE_INITIALIZE_FORK_SAFETY="YES")
    p, heard, code = safe.start([sys.executable, SELF, *[name if a == opts.scenarios else a for a in argv]], copy, env, stdout=subprocess.PIPE), [], 2
    safe.at_end(lambda: stop_groups(note))
    reader = threading.Thread(target=echo, args=(p.stdout, heard), daemon=True)
    reader.start()
    try:
        p.wait(timeout=opts.limit)
        ended = True
    except subprocess.TimeoutExpired:
        ended = False
    safe.stop(p)
    reader.join(5)
    if not ended:
        print(f"COULD NOT CHECK: not finished after {opts.limit:g} s (--limit)")
    elif not note.exists():
        print("COULD NOT CHECK: the run ended early without a verdict")
    else:
        code = int(note.read_text())
    said = b"".join(heard).decode("utf-8", "replace")
    more = note.with_name("heard")
    if code == 1 and spoiled_by(safe, said, more.read_text(encoding="utf-8", errors="replace") if more.exists() else ""):
        return 2
    return code


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="exit 0: every scenario held. 1: a problem was found. 2: something could not be checked.")
    ap.add_argument("scenarios", help="Python scenario file, such as .nobluff/rush.py. Run from the project root")
    ap.add_argument("--schedules", type=int, default=400, help="schedules per Python scenario (default 400)")
    ap.add_argument("--rounds", type=int, default=50, help="rounds per HTTP or command scenario (default 50)")
    ap.add_argument("--seed", type=int, default=1, help="seed for the random schedules (default 1)")
    ap.add_argument("--only", metavar="NAME", help="run one scenario")
    ap.add_argument("--python", metavar="PATH", help="Python that can import the project. Default: the active virtual environment, else .venv, else this Python")
    ap.add_argument("--replay", metavar="SCHEDULE", help="run one printed schedule again; needs --only")
    ap.add_argument("--seconds", type=float, default=60, help="stop trying after this long per scenario (default 60)")
    ap.add_argument("--hang", type=float, default=10, help="seconds without progress that count as stuck (default 10)")
    ap.add_argument("--limit", type=float, default=900, help="stop the whole run after this many seconds (default 900)")
    ap.add_argument("--quick", action="store_true", help="a fast look: at most 60 schedules, 10 rounds and 15 seconds per scenario")
    ap.add_argument("--all", action="store_true", help="keep looking after a failure is confirmed")
    ap.add_argument("--output", action="store_true", help="show what Python actions print")
    Safety.options(ap)
    opts = ap.parse_args()
    if opts.schedules < 10 or opts.rounds < 1 or opts.hang <= 0 or opts.seconds <= 0:
        ap.error("--schedules must be 10 or more, and --rounds, --hang and --seconds above 0")
    if opts.quick:
        opts.schedules, opts.rounds, opts.seconds = min(opts.schedules, 60), min(opts.rounds, 10), min(opts.seconds, 15)
    note = os.environ.get("RUSH_NOTE")
    if not note:
        sys.exit(outer(opts, sys.argv[1:]))
    code = inner(opts)
    for url in list(APPS):
        stop_app(url)
    Path(note).write_text(str(code))
    sys.stdout.flush()
    os._exit(code)


if __name__ == "__main__":
    main()
