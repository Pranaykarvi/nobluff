#!/usr/bin/env python3
"""See how one operation behaves as its data grows. Counts queries, rows, calls, files, memory and
lines run at several sizes, fits the growth, and names the line behind any bad growth.
Python 3.8+ standard library only. Works on temporary copies and uses no network itself."""
import ast
import collections
import dis
import functools
import gc
import importlib.util
import inspect
import json
import math
import os
import random
import re
import signal
import sys
import threading
import time
import traceback
import tracemalloc
import types
from pathlib import Path

CHILD = len(sys.argv) == 3 and sys.argv[1] == "--child"
if not CHILD:  # each measured run starts this file again, so keep that light
    import argparse
    import shutil
    import subprocess
    import tempfile

HELP = """
scenario file:
  def setup(n):          make data of size n, return whatever run() needs. Not counted.
  def run(state):        one call of the operation. Counted.
                         For several, write run_list(state), run_search(state) and so on.
                         They share setup(); each gets fresh data.
  optional: teardown(state); size(state) returning how many items really exist
  LIMITS = {"queries": 10, "memory": "50MB"}      most allowed at any size
  ALLOW = {"rows": "linear", "scan": ["orders"]}  growth that is meant to happen
  PAGE = 20                                       run() should show at most this many items
  REPEAT = False                                  don't call run() again to look for leaks
  With several operations, add settings for one by name:
  LIMITS = {"queries": 10, "search": {"queries": 3}}, PAGE = {"list": 20}, REPEAT = {"search": False}

  sqlite3 is counted by itself. For the rest, `import nobluff` inside the scenario:
  nobluff.watch(obj, "method", returns=x)   count calls to obj.method; returns= fakes the answer
  nobluff.connects(module)                  count statements of another DB-API driver, before connecting
  nobluff.db(conn)                          the same for one open connection
  nobluff.query(sql, rows=0)                record a statement yourself, from a driver's hook
  nobluff.query_log(path)                   read statements that run() adds to a log file
  nobluff.count("name")                     count anything else

names for LIMITS, ALLOW and --max: queries rows calls files bytes memory lines scanned dbsteps
other languages: --from 100=a.log --from 1000=b.log --from 10000=c.log
  each file is a query log, or a JSON object such as {"queries": 12, "rows": 50}

exit: 0 no bad growth found, 1 problem found, 2 could not check
"""
ROW = {  # metric: label, smallest change that counts, share of the value that is noise
    "queries": ("queries", 1, 0.02), "rows": ("rows fetched", 1, 0.02), "calls": ("external calls", 1, 0.02),
    "files": ("files opened", 1, 0.02), "bytes": ("bytes returned", 64, 0.1), "memory": ("peak memory", 1024, 0.15),
    "lines": ("lines run", 20, 0.02), "scanned": ("list items scanned", 20, 0.02), "dbsteps": ("SQLite steps", 200, 0.1)}
ORDER = ["constant", "levels off", "log", "linear", "n log n", "quadratic", "worse than quadratic"]
SHAPES = {"log": math.log, "linear": float, "n log n": lambda n: n * math.log(n), "quadratic": lambda n: float(n) ** 2,
          "worse than quadratic": lambda n: float(n) ** 3}
HOUSEKEEPING = re.compile(r"\s*(begin|commit|end|rollback|savepoint|release|pragma|set|start transaction|explain)\b", re.I)


class Stop(Exception):
    """Could not check. Exit 2."""


def shape(sql):
    """The statement with its varying values removed."""
    s = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    s = re.sub(r"'(?:[^']|'')*'", "?", s)
    s = re.sub(r"--[^\n]*", " ", s)
    s = re.sub(r"%\(\w+\)s|%s|(?<![\w:]):\w+|\$\d+|@p\d+|\?\d+", "?", s)
    s = re.sub(r"(?<![\w\"`.])-?\d+(?:\.\d+)?\b", "?", s)
    s = " ".join(s.split()).rstrip("; ")
    s = re.sub(r"\(\s*\?(?:\s*,\s*\?)+\s*\)", "(?, ...)", s)
    s = re.sub(r"\bin\s*\(\s*\?\s*\)", lambda m: m.group()[:2] + " (?, ...)", s, flags=re.I)
    return re.sub(r"(\((?:\?|\?, \.\.\.)\))(?:\s*,\s*\((?:\?|\?, \.\.\.)\))+", r"\1, ...", s)


# ---------------------------------------------------------------- growth

def fit(sizes, ys, floor=1, noise=0.02):
    """Name the growth of ys. Returns (name, estimate function, whether the fit is close)."""
    top, d = ys[-1], [b - a for a, b in zip(ys, ys[1:])]
    flat = max(floor, noise * max(ys))
    climbs = all(x > 0 for x in d) and top >= 3 * max(ys[0], 1)  # small, but plainly growing
    if max(ys) - min(ys) <= flat and not climbs:
        return "constant", lambda n: max(ys), True
    per = [x / math.log(b / a) for x, a, b in zip(d, sizes, sizes[1:])]
    # Memory grows in jumps, so one slow step there doesn't mean it stopped.
    jumpy = noise >= 0.15 and climbs and math.log(top / max(ys[0], 1)) > 0.6 * math.log(sizes[-1] / sizes[0])
    if not jumpy and (d[-1] <= flat and not climbs or per[-1] < 0.5 * max(per[:-1])):
        return "levels off", lambda n: max(ys), True
    # The first steps may be flat, as with batches; judge from where growth starts.
    use = [i for i, x in enumerate(d) if x > 0]
    use = [i for i in use if all(d[j] > 0 for j in range(i, len(d)))]
    errs = {}
    for name, f in SHAPES.items():
        logs = [(2.0 ** i, math.log(d[i] / (f(sizes[i + 1]) - f(sizes[i])))) for i in use]
        mean = sum(w * v for w, v in logs) / sum(w for w, _ in logs)
        errs[name] = sum(w * (v - mean) ** 2 for w, v in logs) / sum(w for w, _ in logs)
    if len(use) < 2:  # only the last step grew: compare the ends
        p = math.log((top + 1) / (ys[-2] + 1)) / math.log(sizes[-1] / sizes[-2])
        name = "quadratic" if p > 1.7 else "linear" if p > 0.4 else "log"
        close = False
    else:
        best = min(errs.values())
        name = next(k for k in SHAPES if errs[k] <= max(1.5 * best, 0.001))
        close = errs[name] < 0.06
    f = SHAPES[name]
    slope = d[-1] / (f(sizes[-1]) - f(sizes[-2]))
    return name, lambda n: top + slope * (f(n) - f(sizes[-1])), close


def at_least(name, other):
    return ORDER.index(name) >= ORDER.index(other)


# ---------------------------------------------------------------- inside the child process

class Recorder:
    def __init__(self, roots, scenario):
        self.on, self.roots, self.scenario = False, roots, scenario
        self.queries, self.cur, self.setup_rows = {}, None, 0
        self.calls, self.files, self.hosts = collections.Counter(), collections.Counter(), set()
        self.logs, self.lines, self.scans, self.plans, self.real = [], {}, collections.Counter(), {}, False
        self.names, self.probes, self.edges, self.old, self.given = {}, {}, set(), [], None
        self.gens = collections.Counter()

    def rel(self, filename):
        """Path inside the project, or None for code that isn't the project's."""
        if filename in self.names:
            return self.names[filename]
        out = None
        full = os.path.realpath(filename) if not filename.startswith("<") else ""
        for i, r in enumerate(self.roots):
            if full.startswith(r + os.sep):
                out = full[len(r) + 1:]
                if "site-packages" in out or "node_modules" in out.split(os.sep):
                    out = None
                elif i:
                    self.real = True
                break
        self.names[filename] = out
        return out

    def site(self, depth=2):
        """The project line nearest to the event; the scenario itself only if there is nothing else."""
        f, last = sys._getframe(depth), None
        while f:
            r = self.rel(f.f_code.co_filename)
            if r and r != self.scenario:
                return f"{r}:{f.f_lineno}"
            if r and not last:
                last = f"{r}:{f.f_lineno}"
            f = f.f_back
        return last or "unknown"

    def query(self, sql, conn=None, args=(), many=0, rows=0, site=None):
        if isinstance(sql, (bytes, bytearray)):
            sql = sql.decode("utf-8", "replace")
        sql = str(sql)
        if not self.on:
            self.setup_rows += max(1, many)
            return None
        if HOUSEKEEPING.match(sql):
            return None
        key = (shape(sql), site or self.site(3))
        rec = self.queries.get(key)
        if rec is None:
            rec = self.queries[key] = {"n": 0, "rows": 0, "steps": 0}
        rec["n"] += 1
        rec["rows"] += rows
        if conn is not None and key[0] not in self.plans:
            self.cur = None
            self.plans[key[0]] = plan(conn, sql, args)
        return rec


REC = None


def plan(conn, sql, args):
    """SQLite's plan for this statement, and how many rows each scanned table holds."""
    import sqlite3
    out, tip = [], tip_for(sql, args)
    try:
        c = sqlite3.Cursor(conn)
        c.row_factory = None
        steps = [r[3] for r in sqlite3.Cursor.execute(c, "EXPLAIN QUERY PLAN " + sql, *args[:1]).fetchall()]
    except Exception:
        return out
    for s in steps:
        m = re.match(r"SCAN (?:TABLE )?(\w+)(?: AS (\w+))?(.*)", s)
        auto = re.match(r"SEARCH (?:TABLE )?(\w+)(?: AS (\w+))?.*AUTOMATIC", s)
        if not (m or auto) or "CONSTANT ROW" in s or "VIRTUAL TABLE" in s:
            continue
        name = (m or auto).group(1)
        real = re.findall(r"(?:from|join|,)\s+[\"`\[]?(\w+)[\"`\]]?\s+(?:as\s+)?[\"`\[]?" + re.escape(name) + r"\b", sql, re.I)
        for t in [*real, name]:
            try:
                k = sqlite3.Cursor.execute(c, f'SELECT count(*) FROM "{t}"').fetchone()[0]
            except Exception:
                continue
            out.append({"table": t, "rows": k, "step": s, "sort": any("ORDER BY" in x for x in steps), "tip": tip})
            break
    return out


def tip_for(sql, args):
    """What an index can do for this filter, judged by the pattern really used."""
    clean = re.sub(r"'(?:[^']|'')*'", lambda m: m.group().replace("?", "_").replace(":", "_"), sql)
    given = args[0] if args else ()
    for m in re.finditer(r"([\w.\"`]+)\s*\)?\s+(like|glob)\s+(?:lower\(|upper\()?\s*(?:'((?:[^']|'')*)'|(\?)\d*|[:@$](\w+))", clean, re.I):
        col, op, text, mark, name = m.groups()
        try:
            if mark:
                text = given[clean[:m.start(4)].count("?")]
            elif name:
                text = given[name]
        except (KeyError, IndexError, TypeError):
            continue
        if not isinstance(text, str):
            continue
        wild = "*?[" if op.lower() == "glob" else "%_"
        if text[:1] and text[0] in wild:
            return f"An index won't help: the {op.upper()} pattern starts with a wildcard. Use full-text search, or narrow the rows with another filter first."
        return (f"The {op.upper()} pattern is a prefix, so an index can work. Index {col} and search a range: {col} >= 'abc' AND {col} < 'abd'. "
                "Plain LIKE often skips the index because it ignores case.")
    m = re.search(r"\b(?:where|and|or|on)\s+\(?\s*(\w+)\(\s*([\w.]+)[^()]*\)\s*(?:=|<|>|in\b|between\b)", clean, re.I)
    if m:
        return f"A plain index on {m.group(2)} isn't used inside {m.group(1)}(). Index the expression, or store the value ready to compare."
    return ""


class CursorMixin:
    _nb = None

    def execute(self, sql, *a):
        self._nb = REC.query(sql, self.connection, a)
        REC.cur = self._nb
        return super().execute(sql, *a)

    def executemany(self, sql, seq, *a):
        seq = list(seq)
        self._nb = REC.query(sql, many=len(seq))
        REC.cur = self._nb
        return super().executemany(sql, seq, *a)

    def _got(self, rows):
        if self._nb and REC.on:
            self._nb["rows"] += rows

    def fetchone(self):
        REC.cur = self._nb
        r = super().fetchone()
        self._got(r is not None)
        return r

    def fetchmany(self, *a, **k):
        REC.cur = self._nb
        r = super().fetchmany(*a, **k)
        self._got(len(r))
        return r

    def fetchall(self):
        REC.cur = self._nb
        before = self._nb["rows"] if self._nb else 0
        r = super().fetchall()
        if self._nb and self._nb["rows"] == before:  # some versions fetch through __next__
            self._got(len(r))
        return r

    def __next__(self):
        REC.cur = self._nb
        r = super().__next__()
        self._got(1)
        return r


@functools.lru_cache(None)
def counted(cls):
    return type(cls.__name__, (CursorMixin, cls), {})


def patch_sqlite():
    try:
        import sqlite3
        import sqlite3.dbapi2 as dbapi2
    except ImportError:
        return
    real = sqlite3.connect

    @functools.lru_cache(None)
    def connection(cls):
        def cursor(self, factory=sqlite3.Cursor):
            if isinstance(factory, type) and issubclass(factory, sqlite3.Cursor):
                factory = counted(factory)
            return super(new, self).cursor(factory)

        def executescript(self, sql):
            REC.query(sql)
            return super(new, self).executescript(sql)
        new = type(cls.__name__, (cls,), {"cursor": cursor, "executescript": executescript,
                                          "execute": lambda self, *a: self.cursor().execute(*a),
                                          "executemany": lambda self, *a: self.cursor().executemany(*a)})
        return new

    def step():
        if REC.on and REC.cur:
            REC.cur["steps"] += 20

    def connect(*a, **k):
        if len(a) < 6:
            f = k.get("factory", sqlite3.Connection)
            if isinstance(f, type) and issubclass(f, sqlite3.Connection):
                k["factory"] = connection(f)
        c = real(*a, **k)
        c.set_progress_handler(step, 20)
        return c
    sqlite3.connect = dbapi2.connect = connect


class Proxy:
    def __init__(self, real):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_nb", None)

    def __getattr__(self, k):
        return getattr(self._real, k)

    def __setattr__(self, k, v):
        setattr(self._real, k, v)

    def __exit__(self, *a):
        return self._real.__exit__(*a)

    def __enter__(self):
        self._real.__enter__()
        return self


class CursorProxy(Proxy):
    def _run(self, name, sql, a, k, many=0):
        object.__setattr__(self, "_nb", REC.query(sql, many=many))
        r = getattr(self._real, name)(sql, *a, **k)
        return self if r is self._real else r

    def execute(self, sql, *a, **k):
        return self._run("execute", sql, a, k)

    def executemany(self, sql, seq, *a, **k):
        seq = list(seq)
        return self._run("executemany", sql, (seq, *a), k, len(seq))

    def _got(self, n):
        if self._nb and REC.on:
            self._nb["rows"] += n

    def fetchone(self):
        r = self._real.fetchone()
        self._got(r is not None)
        return r

    def fetchmany(self, *a, **k):
        r = self._real.fetchmany(*a, **k)
        self._got(len(r))
        return r

    def fetchall(self):
        r = self._real.fetchall()
        self._got(len(r))
        return r

    def __iter__(self):
        for r in self._real:
            self._got(1)
            yield r

    def __next__(self):
        r = next(self._real)
        self._got(1)
        return r


class ConnProxy(Proxy):
    def cursor(self, *a, **k):
        return CursorProxy(self._real.cursor(*a, **k))

    def execute(self, sql, *a, **k):
        c = CursorProxy(self._real.execute(sql, *a, **k))
        object.__setattr__(c, "_nb", REC.query(sql))
        return c


NOTHING = object()


def helper_module():
    """What the scenario gets from `import nobluff`. Without a recorder it only applies the fakes."""
    m = types.ModuleType("nobluff")

    def count(name, k=1):
        if REC and REC.on:
            REC.calls[str(name), REC.site()] += k

    def watch(obj, attr, label=None, returns=NOTHING):
        real = getattr(obj, attr)
        label = label or f"{getattr(obj, '__name__', type(obj).__name__)}.{attr}"

        async def answer():
            return returns

        @functools.wraps(real)
        def call(*a, **k):
            if REC and REC.on:
                REC.calls[label, REC.site()] += 1
            if returns is NOTHING:
                return real(*a, **k)
            return answer() if inspect.iscoroutinefunction(real) else returns
        # A function placed on a class would receive self only if the original did.
        own = inspect.getattr_static(obj, attr) if isinstance(obj, type) else None
        setattr(obj, attr, staticmethod(call) if isinstance(own, (staticmethod, classmethod)) else call)

    def db(conn):
        return ConnProxy(conn) if REC else conn

    def connects(module):
        real = module.connect
        if REC:
            module.connect = lambda *a, **k: ConnProxy(real(*a, **k))

    def query(sql, rows=0):
        if REC:
            REC.query(sql, rows=rows)

    def query_log(path):
        if REC:
            REC.logs.append([str(path), 0])
    m.count, m.watch, m.db, m.connects, m.query, m.query_log = count, watch, db, connects, query, query_log
    return m


LOOPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
WHOLE = {"sum", "min", "max", "sorted", "list", "set", "tuple", "dict", "frozenset", "any", "all", "deque", "Counter", "copy", "deepcopy",
         "dumps", "fsum", "mean", "median", "OrderedDict", "bytes", "bytearray"}
OWN = {"copy", "sort", "reverse", "replace", "find", "rfind", "split", "splitlines", "encode", "decode", "lower", "upper", "count"}
SEQ = (list, tuple, collections.deque)
TEXT = (str, bytes, bytearray)
ANY = (*SEQ, *TEXT, dict, set, frozenset, collections.OrderedDict, collections.defaultdict, collections.Counter)
Probe = collections.namedtuple("Probe", "kind node text maybe once span within")


def find_probes(source):
    """Operations that walk or copy a whole list or string inside one line, which a line count can't see.
    A line with a loop in it fires once per item. Whatever runs once there is counted on arrival only."""
    found, comps = collections.defaultdict(list), collections.defaultdict(list)

    def look(e):
        if isinstance(e, ast.Compare) and len(e.ops) == 1 and isinstance(e.ops[0], (ast.In, ast.NotIn)):
            return "in"
        if isinstance(e, ast.Subscript) and isinstance(e.slice, ast.Slice) and isinstance(e.ctx, ast.Load):
            return "slice"
        if isinstance(e, ast.Delete) and len(e.targets) == 1 and isinstance(e.targets[0], ast.Subscript):
            return "del"
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute):
            a = e.func.attr
            if a in ("index", "remove") and e.args:
                return "find"
            if a in ("insert", "pop") and e.args:
                return "shift"
            if a in ("extend", "join") and len(e.args) == 1:
                return "arg"
            if a in ("insort", "insort_left", "insort_right") and e.args:
                return "insort"
            if a in OWN:
                return "own"
        if isinstance(e, ast.Call) and e.args and getattr(e.func, "id", getattr(e.func, "attr", "")) in WHOLE:
            return "arg"
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.BitOr)):
            return "join"
        if isinstance(e, ast.AugAssign) and isinstance(e.op, ast.Add):
            return "grow"
        if isinstance(e, ast.Dict) and None in e.keys or isinstance(e, (ast.List, ast.Tuple, ast.Set)) and any(isinstance(x, ast.Starred) for x in e.elts):
            return "spread"
        return None

    def walk(e, loops, maybe, span, within=False):
        kind = look(e)
        if kind:
            found[e.lineno].append((kind, e, maybe, loops, span, within))
        kids = [(k, loops, maybe, span) for k in ast.iter_child_nodes(e)]
        if isinstance(e, (ast.For, ast.AsyncFor)):
            kids = [(e.iter, loops, maybe, (e.body[0].lineno, e.end_lineno))] + [(k, loops, maybe, None) for k in [*e.body, *e.orelse]]
        elif isinstance(e, LOOPS):
            inner = loops + (id(e),)
            comps[e.lineno].append(inner)
            kids = [(k, inner, maybe, None) for k in ([e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt])]
            kids += [(c, inner, maybe, None) for g in e.generators for c in g.ifs]
            kids.append((e.generators[0].iter, loops, maybe, span))
        elif isinstance(e, ast.BoolOp):
            kids = [(k, loops, maybe or i > 0, span) for i, k in enumerate(e.values)]
        elif isinstance(e, ast.IfExp):
            kids = [(e.test, loops, maybe, span), (e.body, loops, True, span), (e.orelse, loops, True, span)]
        elif isinstance(e, ast.Lambda):
            walk(e.body, (), maybe, None, True)
            kids = []
        for k in kids:
            walk(*k, within)
    try:
        walk(ast.parse(source), (), False, None)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    out = {}
    for ln, ps in found.items():
        keep = []
        for kind, e, maybe, loops, span, within in ps:
            deeper = any(len(c) > len(loops) and c[:len(loops)] == loops for c in comps[ln])
            if loops and deeper:
                continue  # can't tell which loop fired; the time check covers it
            text = " ".join((ast.get_source_segment(source, e) or kind).split())
            if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and isinstance(e.func.value, ast.Call):
                inner = " ".join((ast.get_source_segment(source, e.func.value) or "").split())
                text = text[len(inner):] if inner and text.startswith(inner) else text  # `.index(x)` after a long call
            keep.append(Probe(kind, e, text[:70], maybe, bool(deeper or span), span, within))
        if keep:
            out[ln] = keep
    return out


class Cut:
    """A slice, described but not made."""

    def __init__(self, base, start, stop, step):
        self.base, self.start, self.stop, self.n = base, start, stop, len(range(start, stop, step))
        self.step = step


class Sized:
    """A new list whose length is known, but not its order."""

    def __init__(self, n):
        self.n = n


def look_up(e, frame):
    """The value of a simple expression, without running any of the project's code."""
    def value(x):
        if isinstance(x, ast.Constant):
            return x.value
        if isinstance(x, ast.Name):
            return frame.f_locals.get(x.id, frame.f_globals.get(x.id, NOTHING))
        if isinstance(x, ast.Attribute):
            v = value(x.value)
            if isinstance(v, type):
                return vars(v).get(x.attr, NOTHING)
            got = getattr(v, "__dict__", {}).get(x.attr, NOTHING)
            return got if got is not NOTHING or v is NOTHING else next((vars(c)[x.attr] for c in type(v).__mro__ if type(vars(c).get(x.attr)) in ANY), NOTHING)
        if isinstance(x, ast.UnaryOp) and isinstance(x.op, ast.USub):
            v = value(x.operand)
            return -v if type(v) in (int, float) else NOTHING
        if isinstance(x, ast.BinOp) and isinstance(x.op, (ast.Add, ast.Sub, ast.Mult)):
            a, b = value(x.left), value(x.right)
            if type(a) is int and type(b) is int:
                return a + b if isinstance(x.op, ast.Add) else a - b if isinstance(x.op, ast.Sub) else a * b
            return NOTHING
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id == "len" and len(x.args) == 1:
            v = value(x.args[0])
            return v.n if isinstance(v, Cut) else len(v) if type(v) in ANY else NOTHING
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr in ("values", "items", "keys") and not x.args:
            v = value(x.func.value)
            return (v.keys() if x.func.attr == "keys" else v.values() if x.func.attr == "values" else v.items()) if isinstance(v, dict) else NOTHING
        if isinstance(x, (ast.GeneratorExp, ast.ListComp)) and len(x.generators) == 1:
            v = value(x.generators[0].iter)
            return Sized(v.n if isinstance(v, (Cut, Sized)) else len(v)) if isinstance(v, (Cut, Sized)) or type(v) in (*ANY, *VIEWS) else NOTHING
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id in ("sorted", "list", "tuple") and x.args:
            v = value(x.args[0])
            return Sized(v.n if isinstance(v, (Cut, Sized)) else len(v)) if isinstance(v, (Cut, Sized)) or type(v) in (*ANY, *VIEWS) else NOTHING
        if isinstance(x, ast.Subscript):
            v = value(x.value)
            k = x.slice
            if type(k).__name__ == "Index":  # Python 3.8
                k = k.value
            if isinstance(k, ast.Slice):
                parts = [None if q is None else value(q) for q in (k.lower, k.upper, k.step)]
                if type(v) in (*SEQ, *TEXT) and all(q is None or type(q) is int for q in parts):
                    return Cut(v, *slice(*parts).indices(len(v)))
                return NOTHING
            k = value(k)
            if type(v) in ANY and type(k) in (int, str, bytes, float, bool):
                return v[k]
        return NOTHING
    try:
        return value(e)
    except RecursionError:  # the project's own stack is full; let it fail as it would
        raise
    except Exception:
        return NOTHING


VIEWS = (type({}.keys()), type({}.values()), type({}.items()))


def cost(frame, p):
    """(items walked or copied, whether they are characters, whether the figure is certain)."""
    e, sure = p.node, not p.maybe

    def get(x):
        return look_up(x, frame)

    def size(v):
        return v.n if isinstance(v, (Cut, Sized)) else len(v) if type(v) in (*ANY, *VIEWS) else 0

    def text(v):
        return type(v.base if isinstance(v, Cut) else v) in TEXT
    if p.kind == "in" or p.kind == "find":
        v, item = (get(e.comparators[0]), get(e.left)) if p.kind == "in" else (get(e.func.value), get(e.args[0]))
        if isinstance(v, Sized):
            return v.n, False, False
        cut = isinstance(v, Cut)
        base = v.base if cut else v
        if type(v) is VIEWS[1]:
            return len(v), False, sure
        if type(base) not in (*SEQ, *TEXT):
            return 0, False, sure
        if type(item) in (int, str, float, bytes, bool, tuple):
            try:
                at = base.index(item, v.start, v.stop) - v.start + 1 if cut and v.step == 1 else base.index(item) + 1
                return (min(at, v.n) if cut else at), text(v), sure
            except (ValueError, TypeError):
                return size(v), text(v), sure
        return size(v), text(v), False  # it may be found early
    if p.kind == "slice":
        v = get(e)
        return size(v), text(v), sure
    if p.kind == "own":
        v = get(e.func.value)
        if type(v) in (dict, set) and e.func.attr != "copy":
            return 0, False, sure
        return size(v), text(v), sure
    if p.kind == "arg":
        v = get(e.args[0])
        return size(v), text(v), sure
    if p.kind in ("shift", "del"):
        at = e.targets[0] if p.kind == "del" else None
        v = get(at.value if at else e.func.value)
        k = get(at.slice if at and type(at.slice).__name__ != "Index" else at.slice.value if at else e.args[0])
        if type(v) is not list or type(k) is not int:
            return 0, False, sure
        return max(0, len(v) - k if k >= 0 else min(-k, len(v))), False, sure
    if p.kind == "insort":
        return size(get(e.args[0])) // 2, False, False
    if p.kind == "join":
        a, b = get(e.left), get(e.right)
        same = type(a) is type(b) or NOTHING in (a, b) if type(a) in ANY or type(b) in ANY else False
        # Python extends a local string in place, so `s = s + x` is usually cheap.
        cheap = type(a) is str and isinstance(e.left, ast.Name)
        if isinstance(e.op, ast.BitOr) and not isinstance(a, (set, dict, frozenset)) or not same:
            return 0, False, sure
        return size(a) + size(b), text(a) or text(b), sure and not cheap
    if p.kind == "grow":
        v = get(e.target)
        if type(v) not in (str, bytes, tuple):
            return 0, False, sure
        return len(v), text(v), sure and not (type(v) is str and isinstance(e.target, ast.Name))
    if p.kind == "spread":
        parts = [v for k, v in zip(e.keys, e.values) if k is None] if isinstance(e, ast.Dict) else [x.value for x in e.elts if isinstance(x, ast.Starred)]
        return sum(size(get(x)) for x in parts), False, sure
    return 0, False, sure


def handed_over(inner, generator):
    """Follow a project function that the scenario calls itself, and note how much it gives back."""
    REC.given = REC.given or 0
    def outer(frame, event, arg):
        inner(frame, event, arg)
        if event == "return" and type(arg) in (*ANY, int, float, bool):
            k = given_size(arg)
            if generator:  # tracing starts again for every item, so add up by frame
                REC.gens[id(frame)] += k
                k = REC.gens[id(frame)]
            REC.given = max(REC.given, k)
        return outer
    return outer


def given_size(v):
    try:
        return len(v) if type(v) in TEXT else len(json.dumps(v, default=lambda o: "x" * 20))
    except (TypeError, ValueError, RecursionError):
        return 20 * len(v) if type(v) in ANY else 0


def tracer():
    made, last = {}, {}

    def start(frame, event, arg):
        code = frame.f_code
        if code not in made:
            made[code] = watcher(code)
        if made[code] and frame.f_back and REC.rel(frame.f_back.f_code.co_filename) == REC.scenario:
            return handed_over(made[code], bool(code.co_flags & 0x20))
        if made[code] and frame.f_back:
            up = made.get(frame.f_back.f_code)
            if up:
                REC.edges.add((up.who, made[code].who))
        return made[code]

    def watcher(code):
        name = REC.rel(code.co_filename)
        if not name or name == REC.scenario:
            return None
        if name not in REC.probes:
            try:
                REC.probes[name] = find_probes(Path(code.co_filename).read_text("utf-8")) if name.endswith(".py") else {}
            except (OSError, ValueError):
                REC.probes[name] = {}
        lines = {ln for _, _, ln in code.co_lines() if ln} if hasattr(code, "co_lines") else {ln for _, ln in dis.findlinestarts(code)}
        probes = {n: ps for n, every in REC.probes[name].items() if n in lines
                  if (ps := [p for p in every if p.within == (code.co_name == "<lambda>")])}
        seen = REC.lines.setdefault((name, code.co_name, code.co_firstlineno), {})

        def plain(frame, event, arg):
            if event == "line":
                n = frame.f_lineno
                seen[n] = seen.get(n, 0) + 1
            return plain

        def line(frame, event, arg):
            if event == "return":
                last.pop(id(frame), None)
            elif event == "line":
                n = frame.f_lineno
                seen[n] = seen.get(n, 0) + 1
                if n in probes:
                    was = last.get(id(frame))
                    for p in probes[n]:
                        if p.once and was is not None and (was == n or p.span and p.span[0] <= was <= p.span[1]):
                            continue
                        k, chars, sure = cost(frame, p)
                        if k:
                            REC.scans[name, code.co_name, n, p.text, chars, sure] += k
                last[id(frame)] = n
            return line
        out = line if probes else plain
        out.who = f"{name}:{code.co_name}"
        return out
    return start


def answer_size(r):
    """Bytes in the answer, and its item count when that's clear."""
    for a in ("content", "data", "body"):
        v = getattr(r, a, None)
        if isinstance(v, (bytes, str)):
            r = v
            break
    if r is None:
        return 0, None
    if isinstance(r, (bytes, bytearray)):
        return len(r), None
    if isinstance(r, str):
        return len(r.encode("utf-8", "replace")), None
    count = len(r) if isinstance(r, (list, tuple, set)) else max((len(v) for v in r.values() if isinstance(v, (list, tuple))), default=None) if isinstance(r, dict) else None
    try:
        return len(json.dumps(r, default=str)), count
    except (TypeError, ValueError):
        return len(repr(r)), count


def child(job):
    global REC
    out = {"stage": "load"}
    root, scenario = job["root"], job["scenario"]
    sys.path[:] = [p for p in sys.path if os.path.realpath(p or ".") != os.path.dirname(os.path.realpath(__file__))]
    sys.modules["nobluff"] = helper_module()
    counting = job["pass"] == "count"
    if counting:
        REC = Recorder([root, job["real_root"]], scenario)
        patch_sqlite()
        sys.setrecursionlimit(sys.getrecursionlimit() + 40)  # room for the counting itself
    loop = None

    def call(f, *a):
        nonlocal loop
        r = f(*a)
        if not inspect.iscoroutine(r):
            return r
        if not loop:
            import asyncio
            loop = asyncio.new_event_loop()
        return loop.run_until_complete(r)

    def once(state):
        r = call(op, state)
        return list(r) if inspect.isgenerator(r) or hasattr(r, "__next__") else r

    try:
        random.seed(1)
        spec = importlib.util.spec_from_file_location("nobluff_scenario", os.path.join(root, scenario))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ops = [k for k in vars(mod) if (k == "run" or k.startswith("run_")) and callable(getattr(mod, k))]
        for f in ("setup", *(ops or ["run"])):
            if not callable(getattr(mod, f, None)):
                raise AttributeError(f"the scenario needs a {f}() function")
        out["ops"] = ops
        op = getattr(mod, job["op"] or ops[0])
        out["meta"] = {k: getattr(mod, k, None) for k in ("LIMITS", "ALLOW", "PAGE", "REPEAT")}
        json.dumps(out["meta"])
        out["stage"] = "setup"
        began = time.perf_counter()
        if counting:
            audit()
        if job["pass"] == "memory":
            tracemalloc.start()
        random.seed(1)
        state = call(mod.setup, job["n"])
        if callable(getattr(mod, "size", None)):
            out["made"] = call(mod.size, state)
        gc.collect()
        out["setup_time"] = time.perf_counter() - began
        out["stage"] = "run"
        if counting:
            for log in REC.logs:
                log[1] = os.path.getsize(log[0]) if os.path.exists(log[0]) else 0
            trace = tracer()
            REC.on = True
            threading.settrace(trace)
            sys.settrace(trace)
            try:
                r = once(state)
            finally:
                sys.settrace(None)
                threading.settrace(None)
                REC.on = False
            out.update(report_counts())
            out["bytes"], out["items"] = answer_size(r)
        elif job["pass"] == "time":
            gc.freeze()
            cpu, t = time.process_time(), time.perf_counter()
            once(state)
            out["time"], out["cpu"] = time.perf_counter() - t, time.process_time() - cpu
        elif job["pass"] == "sample":
            out["busy"] = sample(lambda: once(state), Recorder([root, job["real_root"]], scenario))
        elif job["pass"] == "memory":
            base = out["state"] = tracemalloc.get_traced_memory()[0]
            tracemalloc.stop()
            tracemalloc.start()
            r = once(state)
            out["memory"] = tracemalloc.get_traced_memory()[1]
        else:
            out["leak"] = leak(lambda: once(state), root, quick=job["pass"] == "leak-size")
        out["stage"] = "teardown"
        if callable(getattr(mod, "teardown", None)):
            call(mod.teardown, state)
        out["stage"] = "done"
    except BaseException as e:
        out["error"] = f"{type(e).__name__}: {e}"[:400]
        if REC and REC.old:
            out["old"] = REC.old
        tb = [f for f in traceback.extract_tb(e.__traceback__) if os.path.realpath(f.filename).startswith(root + os.sep)]
        if tb:
            out["where"] = f"{os.path.relpath(os.path.realpath(tb[-1].filename), root)}:{tb[-1].lineno}"
    Path(job["out"]).write_text(json.dumps(out))
    sys.stdout.flush()
    os._exit(0)  # leftover threads must not hold the process open


def audit():
    ignore = tuple({os.path.realpath(p) + os.sep for p in (sys.prefix, sys.base_prefix)} - {"/" + os.sep, "/usr/", os.sep}) + ("/dev/", "/proc/", "/usr/lib/")

    made = set()

    def hook(event, args):
        if event == "sqlite3.connect" and not REC.on and isinstance(args[0], (str, bytes)):
            p = os.path.realpath(os.fsdecode(args[0]))
            if p not in made and os.path.isfile(p) and os.path.getsize(p):
                REC.old.append(REC.rel(p) or p)
            made.add(p)
        if not REC.on:
            return
        if event == "open" and isinstance(args[0], (str, bytes)):
            p = os.fsdecode(args[0])
            if not p.endswith((".py", ".pyc", ".so", ".pth")) and not os.path.realpath(p).startswith(ignore):
                REC.files[REC.site()] += 1
        elif event == "socket.connect" and isinstance(args[1], tuple) and args[1][0] not in ("127.0.0.1", "::1", "localhost"):
            REC.hosts.add(str(args[1][0]))
    sys.addaudithook(hook)


def report_counts():
    for path, start in REC.logs:
        with open(path, "rb") as f:
            f.seek(start)
            REC.on = True
            for sql, site in read_log(f.read().decode("utf-8", "replace")):
                REC.query(sql, site=site or "query log")
            REC.on = False
    lines = collections.Counter()
    for (f, func, first), seen in REC.lines.items():
        for n, k in seen.items():
            lines[f, func, n] += k
    q = REC.queries
    return {"q": [[s, at, r["n"], r["rows"], r["steps"]] for (s, at), r in q.items()], "plans": REC.plans,
            "call": [[*k, v] for k, v in REC.calls.items()], "file": [[k, v] for k, v in REC.files.items()],
            "line": [[*k, v] for k, v in lines.items()], "scan": [[*k, v] for k, v in REC.scans.items()],
            "hosts": sorted(REC.hosts), "edges": sorted(REC.edges), "old": REC.old, "setup_rows": REC.setup_rows, "given": REC.given, "real": REC.real,
            "queries": sum(r["n"] for r in q.values()), "rows": sum(r["rows"] for r in q.values()),
            "dbsteps": sum(r["steps"] for r in q.values()), "calls": sum(REC.calls.values()), "files": sum(REC.files.values()),
            "lines": sum(lines.values()), "scanned": sum(REC.scans.values())}


def sample(once, rec):
    """Where the time goes: look at the current project line every millisecond."""
    seen = collections.Counter()

    def tick(_, f):
        while f:
            r = rec.rel(f.f_code.co_filename)
            if r and r != rec.scenario:
                seen[f"{r}:{f.f_lineno}", f.f_code.co_name] += 1
                return
            f = f.f_back
    signal.signal(signal.SIGALRM, tick)
    signal.setitimer(signal.ITIMER_REAL, 0.001, 0.001)
    try:
        once()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
    by = collections.Counter()
    for (at, func), k in seen.items():
        by[at.rpartition(":")[0], func] += k
    if not by:
        return None
    (f, func), k = by.most_common(1)[0]
    at = max((x for x in seen if x[1] == func and x[0].rpartition(":")[0] == f), key=seen.get)[0]
    return [at, func, k / sum(seen.values())]


def leak(once, root, budget=10.0, quick=False):
    """Call run() again and again. Memory that is still climbing after hundreds of calls is kept by something."""
    end = time.monotonic() + budget
    done = 0

    def calls(k):
        nonlocal done
        for _ in range(k):
            if time.monotonic() > end:
                return None
            once()
            done += 1
        gc.collect()
        return tracemalloc.get_traced_memory()[0]
    tracemalloc.start()
    if quick:
        a, b = calls(5), calls(20)
        return {"each": (b - a) / 20} if None not in (a, b) else {}
    marks = [calls(10)] + [calls(20) for _ in range(3)]
    if None in marks:
        return {"skipped": f"too slow to repeat; {done} calls made"}
    steps = [b - a for a, b in zip(marks, marks[1:])]
    if min(steps) < 20 * 32:
        return {"calls": done}
    # A cache with a limit fills up, and sqlite3 clears old cursors only now and then.
    # So compare the lowest points of two long stretches.
    calls(100)
    spans = [[calls(25) for _ in range(10)] for _ in range(2)]
    if None in spans[1]:
        early = sum(steps) / 60
        return {"calls": done, "maybe": early} if early > 1024 else {"calls": done}
    each = (min(spans[1]) - min(spans[0])) / 250
    if each < 32 or each < 0.4 * sum(steps) / 60:
        return {"calls": done}
    tracemalloc.stop()
    tracemalloc.start(12)
    end += budget
    calls(5)
    before = tracemalloc.take_snapshot()
    calls(20)
    by = collections.Counter()
    for s in tracemalloc.take_snapshot().compare_to(before, "traceback"):
        for f in reversed(list(s.traceback)):
            full = os.path.realpath(f.filename)
            if full.startswith(root + os.sep):
                by[f"{full[len(root) + 1:]}:{f.lineno}"] += s.size_diff
                break
    where = by.most_common(1)
    return {"calls": done, "each": each, "where": where[0][0] if where and where[0][1] > 0 else None}


# ---------------------------------------------------------------- logs from other languages

SQL_START = re.compile(r"\b(?:INSERT\s+(?:IGNORE\s+)?INTO\b|UPDATE\s+\S+.*?\sSET\b|DELETE\s+FROM\b|REPLACE\s+INTO\b|MERGE\s+INTO\b|WITH\s+(?:RECURSIVE\s+)?\w+.*?\bAS\s*(?:MATERIALIZED\s*)?\(|SELECT\b.*\bFROM\b|SELECT\s*$)", re.I)
UPPER_SELECT = re.compile(r"\bSELECT\s")


def read_log(text):
    """Statements in a query log, each with the source line if the log gives one, as Rails can."""
    out, open_ = [], False
    for raw in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*m", "", raw)
        m = re.match(r"\s*↳ (\S+?:\d+)", line)
        if m:
            if out:
                out[-1][1] = m.group(1)
            open_ = False
            continue
        hit = min((x for x in (SQL_START.search(line), UPPER_SELECT.search(line)) if x), key=lambda x: x.start(), default=None)
        more = open_ and line[:1].isspace() and (not hit or not line[:hit.start()].strip())
        if more:
            out[-1][0] += " " + line.strip()
        elif hit:
            out.append([line[hit.start():], None])
        open_ = bool(more or hit)
    for s in out:
        s[0] = re.split(r"; args=|\s+\[\[|\s+-- (?:params|PARAMETERS)|\"?,\s*\"?(?:params|duration)\"?[:=]", s[0])[0]
    return out


def from_file(path):
    try:
        text = Path(path).read_text("utf-8", "replace")
    except OSError as e:
        raise Stop(f"can't read {path}: {e.strerror}")
    if text.lstrip().startswith("{"):
        try:
            d = json.loads(text)
        except ValueError:
            d = None
        if isinstance(d, dict):
            bad = [k for k, v in d.items() if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0]
            if bad or not d:
                raise Stop(f"{path}: every counter must be a number of 0 or more" + (f" ({', '.join(bad[:3])})" if bad else ""))
            return d
    found = read_log(text)
    if not found:
        raise Stop(f"no SQL statements found in {path}")
    c = collections.Counter((shape(s), at or "") for s, at in found)
    return {"queries": len(found), "q": [[s, at, k, None, 0] for (s, at), k in c.items()]}


# ---------------------------------------------------------------- parent

if CHILD:
    child(json.loads(sys.argv[2]))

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


def git(cwd, *a):
    try:
        r = subprocess.run(["git", *a], cwd=cwd, capture_output=True)
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def stop(message):
    raise Stop(message)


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


def project_files(safe, a):
    """The files to copy: without what git ignores, unless --data names it."""
    ignored = {os.fsdecode(f).rstrip("/") for f in (git(safe.root, "ls-files", "-o", "-i", "-z", "--exclude-standard", "--directory") or b"").split(b"\0") if f}
    data = [safe.inside(d, "--data") for d in a.data]
    for d in data:
        if not os.path.exists(os.path.join(safe.root, d)):
            raise Stop(f"--data does not exist: {d}")
    files, dropped = [], set()
    for f in safe.survey():
        kind, rel, _ = f
        above = [str(p) for p in Path(rel).parents][:-1]
        named = any(safe.under(rel, d) or safe.under(d, rel) for d in data)
        if kind != "deps" and not named and (rel in ignored or dropped.intersection(above) or ignored.intersection(above)):
            dropped.add(rel)
        else:
            files.append(f)
    files = [f for f in files if f[0] != "deps" or not dropped.intersection(str(p) for p in Path(f[1]).parents)]
    if len(files) > 50000:
        raise Stop("too many files here to copy. Run from the project folder")
    safe.check_size([(files, len(a.sizes) * (1 if a.counts_only else 3) + 1)])
    return files


class Runner:
    def __init__(self, a, temp):
        self.a, self.temp, self.k = a, temp, 0
        here = Path.cwd().resolve()
        top = git(here, "rev-parse", "--show-toplevel")
        self.root = Path(os.fsdecode(top).rstrip("\n")).resolve() if top else here
        self.inside = here.relative_to(self.root)
        self.source = Path(a.scenario).resolve()
        if not self.source.is_file() or self.source.suffix != ".py":
            raise Stop(f"the scenario must be a .py file: {a.scenario}")
        self.scenario = self.source.relative_to(self.root) if self.root in self.source.parents else Path("_nobluff_scenario.py")
        self.safe, self.heard = Safety(self.root, a, fail=stop), []
        self.files = project_files(self.safe, a)
        # Compile this file once, or every measured run would do it again.
        self.me = temp / "tool" / "growth.pyc"
        self.me.parent.mkdir()
        try:
            subprocess.run([a.python, "-c", "import sys, py_compile; py_compile.compile(sys.argv[1], sys.argv[2], doraise=True)", str(Path(__file__).resolve()), str(self.me)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not self.me.is_file():
            self.me = Path(__file__).resolve()

    def __call__(self, n, what, op=None):
        self.k += 1
        base = self.temp / f"r{self.k}"
        copy, tmp = base / "p", base / "tmp"
        tmp.mkdir(parents=True)
        self.safe.copy(copy, self.files)
        if self.root in self.source.parents:
            bring(self.safe, copy, self.source)
        else:
            shutil.copy(str(self.source), str(self.safe.target(copy, self.scenario)))
        cwd = copy / self.inside
        cwd.mkdir(parents=True, exist_ok=True)
        path = [str(p) for p in dict.fromkeys((cwd, cwd / "src", copy, copy / "src")) if p.is_dir()]
        env = self.safe.env(copy, cwd, PYTHONHASHSEED="0", TMPDIR=str(tmp))
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([*path, *env["PYTHONPATH"].split(os.pathsep)]))
        job = {"n": n, "op": op, "pass": what, "root": str(copy), "real_root": str(self.root), "scenario": str(self.scenario), "out": str(base / "out.json")}
        began = time.monotonic()
        with open(base / "log", "wb") as log:
            try:
                p = self.safe.start([self.a.python, str(self.me), "--child", json.dumps(job)], cwd, env, stdout=log, stderr=log)
            except OSError as e:
                raise Stop(f"can't start {self.a.python}: {e.strerror}")
            late = False
            try:
                while p.poll() is None and not late:
                    time.sleep(0.004)
                    late = time.monotonic() - began > self.a.timeout
            finally:
                self.safe.stop(p)
        try:
            out = json.loads((base / "out.json").read_text())
        except (OSError, ValueError):
            tail = (base / "log").read_text("utf-8", "replace").strip().splitlines()[-3:]
            out = {"stage": "run", "error": "crashed: " + (" / ".join(tail) or f"exit {p.returncode}")}
            if late:
                out = {"stage": "run", "late": True, "error": f"took more than {self.a.timeout}s"}
        out["took"] = time.monotonic() - began
        if out.get("error"):
            self.heard.append(out["error"])
        self.heard.append((base / "log").read_text("utf-8", "replace")[-20000:])
        shutil.rmtree(base, ignore_errors=True)
        return out


def table(sizes, rows):
    def num(m, v):
        if v is None:
            return "-"
        if m == "time":
            return span(v)
        if m in ("bytes", "memory"):
            return size_text(v)
        return big(v) if v == int(v) else f"{v:,.2f}"
    cells = [["size", *[f"{n:,}" for n in sizes], "growth"]] + [[label, *[num(m, v) for v in ys], g] for m, label, ys, g in rows]
    wide = [max(len(r[i]) for r in cells) for i in range(len(cells[0]))]
    for r in cells:
        print("  ".join([r[0].ljust(wide[0]), *[c.rjust(w) for c, w in zip(r[1:-1], wide[1:-1])], r[-1]]).rstrip())


def big(v):
    """A count people can read: exact while small, rounded once large."""
    for word, k in (("trillion", 1e12), ("billion", 1e9), ("million", 1e6)):
        if v >= k * 0.9995:
            return f"{v / k:,.3g} {word}" if v / k < 1000 else f"{v / k:,.0f} {word}"
    return f"{v:,.0f}" if v < 10000 else f"{round(v, 2 - int(math.log10(v))):,.0f}"


def span(t):
    return f"{t:,.1f}s" if t >= 1 else f"{t * 1000:,.1f}ms"


def duration(t):
    """A deliberately rough time, for estimates."""
    for word, k in (("year", 31536000), ("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        if t >= 1.5 * k or word == "second" and t >= 1:
            v = float(f"{t / k:.1g}") if t / k >= 10 else round(t / k)
            return f"{v:,.0f} {word}" + "s" * (v != 1)
    return f"{float(f'{t * 1000:.1g}'):g}ms"


def plain_name(func):
    return {"<genexpr>": "a generator expression", "<lambda>": "a lambda", "<listcomp>": "a list comprehension", "<setcomp>": "a set comprehension",
            "<dictcomp>": "a dict comprehension", "<module>": "module code"}.get(func, func)


def size_text(v):
    for unit, k in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if v >= k:
            return f"{v / k:.1f}{unit}"
    return f"{v:.0f}B"


def limits_of(raw, extra, known):
    raw = dict(raw or {})
    for x in extra:
        k, _, v = x.partition("=")
        raw[k.strip()] = v.strip()
    out = {}
    for k, v in raw.items():
        m = re.fullmatch(r"([\d.]+)\s*(KB|MB|GB|B)?", str(v), re.I)
        if k not in known:
            raise Stop(f"unknown limit {k!r}. Choose from: {', '.join(known)}")
        try:
            out[k] = float(m.group(1)) * {"KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30}.get((m.group(2) or "").upper(), 1)
        except (AttributeError, ValueError):
            raise Stop(f"limit {k} must be a number, or a size such as 50MB")
    return out


def settings(meta, op, ops):
    """The settings for one operation: the shared ones, then its own."""
    names = {**{o[4:] or o: o for o in ops}, **{o: o for o in ops}}
    out = {}
    for key in ("LIMITS", "ALLOW"):
        given = meta.get(key) or {}
        if not isinstance(given, dict):
            raise Stop(f"{key} must be a dictionary")
        for k, v in given.items():
            if isinstance(v, dict) and k not in names:
                raise Stop(f"{key} names an unknown operation {k!r}")
        out[key] = {k: v for k, v in given.items() if not isinstance(v, dict)}
        for k, v in given.items():
            if isinstance(v, dict) and names[k] == op:
                out[key].update(v)
    for key in ("PAGE", "REPEAT"):
        v = meta.get(key)
        if isinstance(v, dict):
            if set(v) - set(names):
                raise Stop(f"{key} names an unknown operation: {', '.join(sorted(set(v) - set(names)))}")
            v = next((x for k, x in v.items() if names[k] == op), None)
        out[key] = v
    return out


# Rough seconds per unit. Used only to put findings in order.
WEIGHT = {"calls": 0.1, "queries": 1e-3, "rows": 2e-6, "read": 1e-7, "lines": 5e-8, "scanned": 1e-8, "files": 1e-4, "bytes": 1e-9, "kept": 1e-6}


class Judge:
    def __init__(self, sizes, runs, meta, limits, real, root, clock=None):
        self.sizes, self.runs, self.limits, self.real, self.root, self.clock = sizes, runs, limits, real, root, clock
        self.allow, self.page = meta.get("ALLOW") or {}, meta.get("PAGE")
        for k, v in self.allow.items():
            if k == "scan" and isinstance(v, (list, tuple)):
                continue
            if v not in ORDER or k not in ROW and k != "time":
                raise Stop(f"ALLOW[{k!r}] isn't valid. Use a metric or time with one of: {', '.join(ORDER)}, or scan with a list of tables")
        self.found, self.growth, self.guess, self.close, self.ys, self.unseen = [], {}, {}, {}, {}, False
        keys = [*ROW] + sorted({k for r in runs for k, v in r.items() if k not in ROW and k in r.get("custom", ())})
        for m in keys:
            ys = [r.get(m) for r in runs]
            if None in ys:
                continue
            self.ys[m] = ys
            self.growth[m], self.guess[m], self.close[m] = fit(sizes, ys, *(ROW.get(m) or (m, 1, 0.02))[1:])

    def add(self, bad, text, unit, ys, at="", cost=None):
        """One finding. Its cost at the real size decides the order."""
        name, guess, _ = fit(self.sizes, ys)
        f = {"bad": bad, "text": text, "at": at, "metric": unit, "ys": ys, "more": [], "grows": at_least(name, "linear"),
             "cost": WEIGHT.get(unit, 1e-9) * (cost if cost is not None else self.later(ys))}
        self.found.append(f)
        return f

    def later(self, ys):
        return max(ys[-1], fit(self.sizes, ys)[1](self.real)) if self.real and self.real > self.sizes[-1] else ys[-1]

    def ahead(self, ys, show=big):
        return f", about {show(self.later(ys))} at size {self.real:,}" if self.real and self.real > self.sizes[-1] else ""

    def series(self, field, keylen, at=-1):
        """{key: value per size} for the detail lists the child sent."""
        out = collections.defaultdict(lambda: [0] * len(self.sizes))
        for i, r in enumerate(self.runs):
            for row in r.get(field, ()):
                out[tuple(row[:keylen])][i] += row[at] or 0
        return out

    def fine(self, m):
        """The stated limit holds at the real size, or this growth was allowed."""
        if m in self.allow:
            return at_least(self.allow[m], self.growth[m])
        return bool(self.real and m in self.limits and max(max(self.ys[m]), self.guess[m](self.real)) <= self.limits[m])

    def code(self, at, said=""):
        f, _, n = at.rpartition(":")
        try:
            text = " ".join((self.root / f).read_text("utf-8", "replace").splitlines()[int(n) - 1].split())
        except (OSError, ValueError, IndexError):
            return ""
        sql = re.search(r"(?:select|insert|update|delete|with)\s[^'%?\"]{15,40}", said, re.I)
        return "" if sql and sql.group()[:30] in text else f"\n           {text[:110]}"

    def rate(self, ys):
        return (ys[-1] - ys[0]) / (self.sizes[-1] - self.sizes[0])

    def queries(self):
        if "queries" not in self.ys:
            return
        named, sites = False, {}
        counts, rows, steps = self.series("q", 2, 2), self.series("q", 2, 3), self.series("q", 2, 4)
        top = f"{self.sizes[-1]:,}"
        for (sql, at), ys in sorted(counts.items(), key=lambda x: -x[1][-1]):
            text, f = sql[:220], None
            if at_least(fit(self.sizes, ys)[0], "linear"):
                named = True
                rate = self.rate(ys)
                same = sites.get(at) if at and at != "query log" and rate >= 0.05 else None
                if same:
                    same["more"].append(f"The same line also sends, {ys[-1]:,} times: {text}")
                    f = same
                elif rate < 0.05:
                    f = self.add(False, f"sent in batches, about one per {1 / rate:,.0f} items. Usually fine: {text}", "queries", ys, at)
                elif self.fine("queries"):
                    f = self.add(False, f"one query per item, but within what you allowed: {ys[-1]:,} times at size {top}: {text}", "queries", ys, at)
                elif re.match(r"\s*(insert|update|delete|replace|merge)\b", sql, re.I):
                    f = self.add(False, f"one write per item, {ys[-1]:,} at size {top}. Fine for a small import; otherwise batch it: {text}", "queries", ys, at)
                else:
                    f = self.add(True, f"query count grows with the data (N+1): sent {ys[-1]:,} times at size {top}, {ys[0]:,} at size {self.sizes[0]:,}{self.ahead(ys)}: {text}", "queries", ys, at)
                    sites[at] = f
            elif ys[-1] >= 10:
                f = self.add(False, f"same query sent {ys[-1]:,} times in one call, though the count has stopped growing. Likely once per item shown: {text}", "queries", ys, at)
            self.scan(sql, at, ys, rows[sql, at], steps[sql, at], f)
        if at_least(self.growth["queries"], "linear") and not named and not self.fine("queries"):
            ys = self.ys["queries"]
            self.add(self.rate(ys) >= 0.05, f"query count grows with the data, {ys[0]:,.0f} to {ys[-1]:,.0f}{self.ahead(ys)}", "queries", ys)

    def scan(self, sql, at, times, rows, steps, joined):
        each = [s / max(t, 1) for s, t in zip(steps, times)]
        got = [r / max(t, 1) for r, t in zip(rows, times)]
        if re.match(r"\s*(insert|replace)\b(?!.*\bselect\b)", sql, re.I):
            return
        # SQLite counts a whole table in one step, so count(*) needs its own rule.
        whole = re.search(r"\bcount\(\*\)", sql, re.I) and not re.search(r"\bwhere\b", sql, re.I)
        lucky = [s for s in self.runs[-1]["plans"].get(sql, []) if "USING" not in s["step"] and not s["sort"] and s["rows"] > 3 * max(got[-1], 1)
                 and s["rows"] >= self.sizes[-1] / 2 and s["table"] not in (self.allow.get("scan") or ())]
        if lucky and times[-1] and re.search(r"\bwhere\b.*\blimit\b", sql, re.I) and not at_least(fit(self.sizes, each, 100, 0.1)[0], "linear"):
            self.add(False, f"no index is used on {lucky[0]['table']}. It was quick only because enough matches came early. "
                            f"Try a value with few or no matches: {sql[:220]}", "read", times, at)
            return
        if not times[-1] or not (whole or at_least(fit(self.sizes, each, 100, 0.1)[0], "linear")) or at_least(fit(self.sizes, got)[0], "linear"):
            return
        plans = [r["plans"].get(sql, []) for r in self.runs]
        held = {}
        for i, p in enumerate(plans):
            for s in p:
                held.setdefault(s["table"], [0] * len(plans))[i] = s["rows"]
        text = sql[:220]

        def say(bad, words, read):
            total = [r * t for r, t in zip(read, times)]
            if joined:  # the same statement already has a message
                joined["more"].append("Each one also " + words)
                joined["bad"] |= bad
                joined["cost"] += WEIGHT["read"] * self.later(total)
                joined["grows"] = True
            else:
                self.add(bad, f"{'full scan of a growing table: ' if bad else ''}{words} Query: {text}", "read", total, at)
        for s in plans[-1]:
            read = held[s["table"]]
            if s["table"] in (self.allow.get("scan") or ()):
                return
            if not at_least(fit(self.sizes, read)[0], "linear"):
                continue
            why = f"reads all {s['rows']:,} rows of {s['table']}{self.ahead(read)}, to give {got[-1]:,.0f}."
            if re.search(r"\boffset\b", sql, re.I) and not s["sort"]:
                say(False, f"{why} Deep pages with OFFSET walk past every skipped row.", read)
            elif re.search(r"\b(where|join)\b", sql, re.I) or s["sort"] and re.search(r"\blimit\b", sql, re.I):
                say(True, f"{why} {s['tip'] + ' ' if s.get('tip') else ''}".rstrip(), read)
            else:
                say(False, f"{why} No index fixes a count or sum over a whole table; store or cache it if this runs often.", read)
            return
        if not whole:
            say(False, f"makes SQLite work harder as the data grows, {each[0]:,.0f} to {each[-1]:,.0f} steps.", [e / 5 for e in each])

    def rows(self):
        ys, larger = self.ys.get("rows"), "bytes" in self.ys and at_least(self.growth["bytes"], "linear")
        given = [r.get("given") for r in self.runs]
        # A list that the scenario built from many small answers is not the project's answer.
        grows = larger and not self.fine("bytes") and bool(self.page or None in given or at_least(fit(self.sizes, given, 64, 0.1)[0], "linear"))
        loads = ys and at_least(self.growth["rows"], "linear") and not self.fine("rows")
        many = {x["at"] for x in self.found if x["metric"] == "queries" and x["grows"]}
        who = max(((k, v) for k, v in self.series("q", 2, 3).items() if k[1] not in many or not k[1]), key=lambda x: x[1][-1], default=None)
        sql, at = who[0] if who and who[1][-1] else ("", "")
        out = f"the answer itself grows, to {size_text(self.ys['bytes'][-1])} at size {self.sizes[-1]:,}{self.ahead(self.ys['bytes'], size_text)}" if grows else ""
        if loads and sql and at_least(fit(self.sizes, who[1])[0], "linear"):
            ys = who[1]
            items = [r.get("items") for r in self.runs]
            page = self.page or (items[-1] if not larger and None not in items and items[-1] >= 2 and "bytes" in self.ys else None)
            if page and ys[-1] >= 5 * page and self.rate(ys) >= 0.05:
                f = self.add(True, f"loads far more than it shows: {ys[-1]:,} rows fetched at size {self.sizes[-1]:,}{self.ahead(ys)}, for {page:,} items. Let the database filter and page: {sql[:220]}", "rows", ys, at)
                if out:
                    f["more"].append(f"It returns them too: {out}.")
                return
            if not larger and "bytes" in self.ys:
                self.add(False, f"{ys[-1]:,} rows fetched{self.ahead(ys)}, for an answer that stays the same size. Could the database do this sum or filter? {sql[:220]}", "rows", ys, at)
        if out:
            self.add(bool(self.page), f"{out}. Fine for an export; a page or API list needs paging", "bytes", self.ys["bytes"])

    def calls(self):
        for (label, at), ys in self.series("call", 2).items():
            if at_least(fit(self.sizes, ys)[0], "linear") and self.rate(ys) >= 0.05:
                self.add(not self.fine("calls"), f"one external call per item: {label} called {ys[-1]:,} times at size {self.sizes[-1]:,}{self.ahead(ys)}", "calls", ys, at)
        for (at,), ys in self.series("file", 1).items():
            if at_least(fit(self.sizes, ys)[0], "linear") and not self.fine("files"):
                self.add(False, f"opens more files as the data grows, {ys[-1]:,} at size {self.sizes[-1]:,}{self.ahead(ys)}", "files", ys, at)

    def work(self):
        """Quadratic lines and hidden list work, one message per function, and none for what it calls."""
        best, others = {}, collections.defaultdict(list)
        for kind, field, k in (("lines", "line", 3), ("scanned", "scan", 6)):
            if self.fine(kind):
                continue
            series = self.series(field, k)
            if kind == "scanned":  # join the costs that share a line
                lines = collections.defaultdict(list)
                for key, ys in series.items():
                    if at_least(fit(self.sizes, ys, 20)[0], "quadratic"):
                        lines[key[:3] + (key[4],)].append((key, ys))
                series = {}
                for group in lines.values():
                    group.sort(key=lambda x: (not x[0][5], -x[1][-1]))
                    group = [x for x in group if x[1][-1] >= group[0][1][-1] / 10]
                    names = list(dict.fromkeys(k[3] for k, _ in group))[:3]
                    k = group[0][0]
                    series[k[:3] + ("` and `".join(names),) + k[4:]] = [sum(t) for t in zip(*(ys for _, ys in group))]
            for key, ys in series.items():
                g, guess, close = fit(self.sizes, ys, 20)
                if not at_least(g, "quadratic") or ys[-1] < 2 * self.sizes[-1]:
                    continue
                who = f"{key[0]}:{key[1]}"
                chars = kind == "scanned" and key[4]
                price = WEIGHT[kind] * self.later(ys) * (0.1 if chars else 1)
                if chars and not key[5] and self.clock and not self.steep():
                    continue  # Python extended the string in place, and the time agrees
                sure = close and (kind == "lines" or key[5] or self.steep())
                if kind == "scanned":
                    others[who].append((price, key))
                if who not in best or (sure, price) > best[who][:2]:
                    best[who] = (sure, price, kind, key, ys, g)
        calls = collections.defaultdict(set)
        for r in self.runs:
            for a, b in r.get("edges", ()):
                calls[a].add(b)

        def reach(a):
            out, todo = set(), [a]
            while todo:
                for b in calls[todo.pop()] - out:
                    out.add(b)
                    todo.append(b)
            return out
        under = {w: reach(w) for w in best}
        for who, (sure, price, kind, key, ys, g) in best.items():
            boss = [b for b in best if b != who and who in under[b] and best[b][0] >= sure and at_least(best[b][5], g)
                    and (b not in under[who] or best[b][1] > price)]
            if boss:
                continue
            at = f"{key[0]}:{key[2]}"
            unit = "characters" if kind == "scanned" and key[4] else "items"
            what = f"this line ran {big(ys[-1])} times" if kind == "lines" else f"`{key[3]}` went through {big(ys[-1])} {unit} in all"
            f = self.add(sure, f"{g} work in {plain_name(key[1])}: {what} at size {self.sizes[-1]:,}{self.ahead(ys)}", kind, ys, at)
            f["cost"] = price
            if not sure and kind == "scanned":
                f["more"].append("This is the most it could be. " + ("The time taken did not show it." if self.clock else "Time was not measured."))
            rest = [f"`{k[3]}` on line {k[2]}" for p, k in sorted(others[who], key=lambda x: -x[0]) if k[2] != key[2] and p >= price / 10]
            if rest:
                f["more"].append(f"Quadratic in the same function too: {', '.join(rest[:3])}.")
            also = [plain_name(b.split(":")[-1]) for b in best if b in under[who] and b != who and best[b][3][2] != key[2]]
            if also:
                f["more"].append(f"The same loop drives: {', '.join(also[:4])}.")
        m = "memory"
        if m in self.ys and at_least(self.growth[m], "quadratic") and self.ys[m][-1] > 1 << 20 and not self.fine(m):
            self.add(self.close[m], f"peak memory growth is {self.growth[m]}, {size_text(self.ys[m][-1])} at size {self.sizes[-1]:,}{self.ahead(self.ys[m], size_text)}", m, self.ys[m])
        logs = not any(k in r for r in self.runs for k in ("line", "q"))
        for m, ys in self.ys.items():
            if m not in ROW and at_least(self.growth[m], "quadratic"):
                self.add(False, f"{m} growth is {self.growth[m]}", m, ys)
            elif logs and m in ("lines", "rows", "dbsteps") and at_least(self.growth[m], "quadratic") and not self.fine(m):
                self.add(True, f"{ROW[m][0]} growth is {self.growth[m]}, {ys[-1]:,.0f} at size {self.sizes[-1]:,}", m, ys)
            elif m == "calls" and logs and at_least(self.growth[m], "linear") and not self.fine(m) and self.rate(ys) >= 0.05:
                self.add(True, f"external calls grow with the data, to {ys[-1]:,.0f} at size {self.sizes[-1]:,}{self.ahead(ys)}", m, ys)

    def steep(self):
        return bool(self.clock and self.clock["power"] > 1.45 and self.clock["last"] >= 0.02)

    def hidden(self):
        """The net under everything else: time that grows faster than anything counted."""
        c = self.clock
        if not c or c["last"] < 0.02:
            return
        a, b = c["sizes"][-2:]
        known = max([math.log(max(self.guess[m](b), 1) / max(self.guess[m](a), 1)) / math.log(b / a)
                     for m in ("lines", "scanned", "dbsteps", "queries", "rows", "calls", "files", "bytes") if m in self.ys] + [0])
        allowed = self.allow.get("time")
        power = c["power"]
        name = "worse than quadratic" if long_slope(c) > 2.6 else "quadratic" if power > 1.6 else "faster than linear" if power > 1.45 else "linear"
        if allowed and at_least(allowed, name if name in ORDER else "n log n"):
            return
        steep = power > 1.45 and power > known + 0.35
        leaning = not steep and power > 1.25 and power > known + 0.2 and c["last"] >= 0.1
        # A list search already reported explains its own time.
        if (steep or leaning) and any(f["metric"] in ("scanned", "lines") and f["bad"] for f in self.found):
            return
        if not steep and not leaning and not (power > 0.7 and known < 0.3):
            return
        where, at = "", ""
        if c.get("busy"):
            at, func, share = c["busy"]
            where = f" About {share:.0%} of it is in {plain_name(func)}."
        shown = ", ".join(f"{span(t)} at {n:,}" for n, t in zip(c["sizes"], c["times"]))
        if steep:
            self.unseen = True
            text = f"time grows faster than anything counted, {'' if name == 'faster than linear' else 'roughly '}{name}: {shown}.{where} Look for slow work hidden inside one line or a library"
        elif leaning:
            text = f"time grows a little faster than anything counted: {shown}.{where} This can be normal for big data, or the start of something worse. Try larger --sizes"
        else:
            text = f"time grows about in line with the data, though nothing counted does: {shown}.{where} Fine for a report; not for a page"
        f = self.add(False, text, "time", [1] * len(self.sizes), at)
        f["cost"], f["grows"] = c["last"], True

    def limit(self):
        """Put a broken limit on the finding that causes it, or report it alone."""
        for m, most in self.limits.items():
            ys = self.ys.get(m)
            if ys is None:
                raise Stop(f"there is a limit on {m}, but {m} wasn't measured")
            show, label = size_text if m in ("bytes", "memory") else big, ROW.get(m, (m,))[0]
            over = next((i for i, y in enumerate(ys) if y > most), None)
            if over is not None:
                text, bad = f"{label} is {show(ys[over])} at size {self.sizes[over]:,}. The limit is {show(most)}", True
            elif self.real and self.guess[m](self.real) > most:
                text, bad = f"{label} would be about {show(self.guess[m](self.real))} at size {self.real:,}. The limit is {show(most)}. This is an estimate", self.close[m]
            else:
                continue
            head = "over the limit" if over is not None else "heading over the limit"
            own = [f for f in self.found if f["metric"] == m]
            if sum(f["ys"][-1] for f in own) < ys[-1] / 2:
                near = {"memory": ("rows", "bytes"), "bytes": ("rows",), "dbsteps": ("read", "queries"), "lines": ("scanned", "queries", "rows")}
                own = [f for f in self.found if f["metric"] in near.get(m, ()) and f["grows"] and self.growth[m] != "constant"]
            cause = max(own, key=lambda f: (f["cost"], f["ys"][-1]), default=None)
            if cause:
                cause["more"].insert(0, f"{head[0].upper()}{head[1:]}: {text}.")
                cause["bad"] |= bad
            else:
                self.add(bad, f"{head}: {text}", m, ys)

    def all(self):
        self.queries()
        self.rows()
        self.calls()
        self.work()
        self.hidden()

    def leaks(self, leaks):
        if leaks and leaks.get("each"):
            sizes, ys = leaks["sizes"], leaks["ys"]
            _, guess, _ = fit(sizes, ys, 64, 0.1) if len(ys) > 2 else ("", lambda n: ys[-1], True)
            text = f"memory keeps growing across repeated calls: about {size_text(ys[0])} more per call at size {sizes[0]:,}"
            if len(ys) > 1:
                text += f", {size_text(ys[-1])} at size {sizes[-1]:,}"
            most = ys[-1]
            if self.real and self.real > sizes[-1]:
                most = max(guess(self.real), 0)
                text += f", so about {size_text(most)} per call at size {self.real:,}" + ("" if len(ys) > 2 else " or more")
            f = self.add(True, f"{text}. Still climbing after {leaks['calls']} calls", "kept", [1] * len(self.sizes), leaks["where"] or "", most)
            f["grows"] = True
        elif leaks and leaks.get("maybe"):
            self.add(False, f"memory grew by about {size_text(leaks['maybe'])} per call over {leaks['calls']} calls at size {self.sizes[0]:,}. Too slow to tell a leak from a cache that fills up", "kept", [1] * len(self.sizes), "", leaks["maybe"])

    def show(self):
        for f in sorted(self.found, key=lambda f: (not f["bad"], not f["grows"], -f["cost"])):
            at = f"\n           from {f['at']}{self.code(f['at'], f['text'])}" if f["at"] else ""
            print(f"{'PROBLEM' if f['bad'] else 'CHECK':<8} {f['text']}{at}" + "".join(f"\n           {x}" for x in f["more"]))
        return sum(f["bad"] for f in self.found), sum(not f["bad"] for f in self.found)


LEFTOVER = re.compile(r"already exists|UNIQUE constraint|duplicate (?:key|entry)|IntegrityError|FileExistsError|database is locked", re.I)


def setup_failed(r, n, first, python):
    """Say plainly when old data, not the scenario, broke setup()."""
    where = f" at {r['where']}" if r.get("where") else ""
    text = f"{r['stage']} failed at size {n:,}: {r['error']}{where}" + python_hint(r["error"], python)
    if r["stage"] == "setup" and (r.get("old") or LEFTOVER.search(r["error"])):
        text += "\nsetup() met data that was already there"
        if r.get("old"):
            text += f": {', '.join(sorted(set(r['old']))[:3])}"
        text += (", left by an earlier run or copied from your project." if first else ". The size before it used the same place and left it full.")
        text += ("\nUse a new database in setup(): sqlite3.connect(':memory:'), or a file in tempfile.mkdtemp(). "
                 "For a shared server, empty the tables first. Delete an old file only if you know it's disposable.")
    return Stop(text)


def climb(run, op, a, sizes, first, extra):
    """Time run() without counting, at larger sizes, until it takes long enough to judge."""
    best = {n: [r["time"], r["cpu"]] for n, r in zip(sizes, first)}
    cap = max(sizes[-1], a.real) if a.real else sizes[-1] * 64
    pts, end, broke, why = list(sizes), time.monotonic() + 40, None, ""

    def again(n):
        got = run(n, "time", op)
        if not got.get("error"):
            old = best.get(n, [math.inf, math.inf])
            best[n] = [min(old[0], got["time"]), min(old[1], got["cpu"])]
        return got
    ready, stop = first[-1].get("setup_time", 0), "it is the real size" if a.real else "it is 64 times the largest counted size"
    while pts[-1] < cap:
        t = best[pts[-1]][0]
        slope = math.log(max(t, 1e-7) / max(best[pts[-2]][0], 1e-7)) / math.log(pts[-1] / pts[-2])
        # Fast linear work can cover slow quadratic work for a while, so an in-between slope needs a longer look.
        if t >= 0.2 and not 1.12 < slope < 1.6:
            stop = "that was long enough to judge"
            break
        n = min(cap, int(pts[-1] * min(4.0, math.sqrt((6 if t >= 0.1 else 1.6) / max(t, 1e-6)))))
        if n < pts[-1] * 1.5:
            stop = "the next size would take too long" if n < cap else "the real size is close to it"
            break
        if ready * n / pts[-1] > 10 or time.monotonic() > end:
            why = "making more data takes too long"
            break
        got = again(n)
        if got.get("error"):
            if got["stage"] == "run" and not got.get("late"):
                broke = (n, got["error"] + (f" at {got['where']}" if got.get("where") else ""))
            else:
                why = f"{got['stage']} failed at size {n:,}: {got['error']}"
            break
        ready = got["setup_time"]
        pts.append(n)
    last = pts[-3:]

    def read():
        wall = best[last[-1]][0]
        k = 1 if best[last[-1]][1] >= 0.7 * wall else 0  # CPU time is steadier on a busy machine
        ts = [max(best[n][k], 1e-7) for n in last]
        return ts, math.log(ts[-1] / ts[-2]) / math.log(last[-1] / last[-2])
    for n in last * (2 if best[last[-1]][0] >= 0.005 else 0):
        again(n)
    ts, power = read()
    if 1.3 < power < 1.8 and ts[-1] >= 0.02:  # make sure before saying so
        for n in last[-2:] * 3:
            again(n)
        ts, power = read()
    stop = why or (f"run() failed at size {broke[0]:,}" if broke else stop)
    out = {"stop": stop, "sizes": last, "times": ts, "power": power, "last": ts[-1], "broke": broke, "top": last[-1]}
    if ts[-1] >= 0.02:
        out["busy"] = run(last[-1], "sample", op).get("busy")
    elif why or broke:
        extra.append(f"at the largest size timed, {last[-1]:,}, run() took {ts[-1] * 1000:,.1f}ms. That is too fast to rule out hidden work"
                     + (f"; {why}" if why else "") + ". Try larger --sizes")
    return out


def long_slope(c):
    """The growth over every size timed. Steadier than the last step, which memory limits can bend."""
    slope = math.log(c["times"][-1] / c["times"][0]) / math.log(c["sizes"][-1] / c["sizes"][0])
    return min(c["power"], max(slope, 1.0))


def project(c, n):
    """Rough time at size n, from the last two timed sizes: a linear part plus a quadratic part."""
    (a, b), (ta, tb) = c["sizes"][-2:], c["times"][-2:]
    if n <= b:
        return None
    bend = (tb / b - ta / a) / (b - a)
    line = tb / b - bend * b
    if c["power"] > 2.2 or line < 0:
        return tb * (n / b) ** min(long_slope(c), 3.5)
    if bend <= 0 or c["power"] < 1.15:  # a slight bend is more likely noise than quadratic work
        return max(tb, tb + (tb - ta) / (b - a) * (n - b))
    return line * n + bend * n * n


def measure(run, a, op, start):
    """Everything about one operation. `start` is a first count run that was already made."""
    sizes, runs, extra, short, broke = [], [], [], None, None
    ops = start["ops"]
    for n in a.sizes:
        r = start if n == a.sizes[0] and op == ops[0] else run(n, "count", op)
        if r.get("error"):
            where = f" at {r['where']}" if r.get("where") else ""
            if r.get("late") and len(sizes) >= 3:
                short = f"size {n:,} took more than {a.timeout}s while being counted, so it was left out. Raise --timeout or use smaller sizes"
                break
            if r["stage"] == "run" and sizes and not r.get("late"):
                broke = f"{op}() works at size {sizes[-1]:,} and fails at size {n:,}: {r['error']}{where}"
                break
            raise setup_failed(r, n, not sizes, a.python)
        for what in () if a.counts_only else ("memory", "time"):
            got = run(n, what, op)
            if got.get("error"):
                extra.append(f"no {what} figure for size {n:,}: {got['error']}")
            r.update({k: got[k] for k in ("memory", "state", "time", "cpu") if k in got})
        sizes.append(n)
        runs.append(r)
    meta = settings(runs[0]["meta"], op, ops)
    leaks = clock = None
    if a.counts_only:
        extra.append("memory and time were not measured, so slow work hidden inside one line could be missed")
    elif not broke:
        if all("time" in r for r in runs):
            clock = climb(run, op, a, sizes, runs, extra)
        if meta["REPEAT"] is not False:
            got = run(sizes[0], "leak", op)
            leaks = got.get("leak")
            if not leaks:
                extra.append(f"memory over repeated calls was not checked: {op}() can't be repeated ({got.get('error')}). Set REPEAT = False if that's expected")
            elif leaks.get("skipped"):
                extra.append(f"memory over repeated calls was not checked: {leaks['skipped']}")
            elif leaks.get("each"):
                leaks["sizes"], leaks["ys"] = [sizes[0]], [leaks["each"]]
                for n in sizes[1:]:
                    each = (run(n, "leak-size", op).get("leak") or {}).get("each")
                    if each:
                        leaks["sizes"].append(n)
                        leaks["ys"].append(each)
    if any(r["hosts"] for r in runs):
        extra.append(f"{op}() reached the network: {', '.join(sorted({h for r in runs for h in r['hosts']}))}. Fake it with nobluff.watch(..., returns=...)")
    if any(r["real"] for r in runs):
        extra.append("some code ran from the real project folder and not the copy. Look for absolute paths")
    old = sorted({x for r in runs for x in r.get("old", ())})
    if old:
        extra.append(f"setup() opened a database that already had data: {', '.join(old[:3])}. Old rows may be mixed in with the new")
    return sizes, runs, meta, leaks, clock, extra, short, broke


def grew(sizes, runs):
    """Proof that setup() made more data at each size."""
    made = [r.get("made") for r in runs]
    if None not in made:
        return made[-1] > made[0]
    tables = collections.defaultdict(list)
    for r in runs:
        for p in r["plans"].values():
            for s in p:
                tables[s["table"]].append(s["rows"])
    series = [[r.get(k, 0) for r in runs] for k in ("setup_rows", "queries", "rows", "lines", "calls", "scanned", "files")]
    return (any(max(v) > min(v) for v in tables.values()) or any(ys[-1] > 1.5 * ys[0] + 5 for ys in series)
            or runs[-1].get("state", 0) - runs[0].get("state", 0) > max(500, sizes[-1] - sizes[0]))


def report(a, root, sizes, runs, meta, leaks, clock, extra, short, broke):
    """Print the result for one operation. Returns the exit code, its cost at the real size, and a rough time there."""
    known = [*ROW] + (runs[0].get("custom") or [])
    limits = limits_of(meta.get("LIMITS"), a.max, known)
    if broke:
        print(f"PROBLEM  {broke}\n\nBREAKS AS DATA GROWS. Growth was not judged. Fix this and run again.")
        return 1, math.inf, None
    if not a.files:
        if not any(r[k] for r in runs for k in ("queries", "calls", "files", "lines")):
            raise Stop("no project code, query or call was seen in run(), so nothing was checked")
        if not grew(sizes, runs):
            raise Stop("nothing grew with n. Check that setup(n) really makes n items; add size(state) to prove it")
        if not runs[-1]["lines"]:
            extra.append("no lines of this project's own code ran inside run(). Only database and call counts mean anything")
    j = Judge(sizes, runs, meta, limits, a.real, root, clock)
    j.all()
    j.leaks(leaks)
    j.limit()
    if clock and clock["broke"]:
        n, e = clock["broke"]
        f = j.add(bool(a.real), f"works at size {clock['top']:,} and fails at size {n:,}: {e}", "time", [1] * len(sizes))
        f["cost"], f["grows"] = math.inf, True

    def label(m):
        text = j.growth[m] + ("" if j.close[m] else ", roughly")
        return text + (f"; about {size_text(v) if m in ('bytes', 'memory') else big(v)} at {a.real:,}" if a.real and j.growth[m] not in ("constant", "levels off") and (v := j.guess[m](a.real)) is not None else "")
    shown = [(m, ROW.get(m, (m,))[0], ys, label(m)) for m, ys in j.ys.items() if any(ys) or m in limits]
    if all("time" in r for r in runs):
        shown.append(("time", "time", [r["time"] for r in runs], "rough" if clock else "rough, one run each"))
    flat = [x for x in shown if x[3] == "constant"]
    table(sizes, [x for x in shown if x not in flat])
    if flat:
        print("same at every size: " + ", ".join(f"{name} {size_text(max(ys)) if m in ('bytes', 'memory') else big(max(ys))}" for m, name, ys, _ in flat))
    later = None
    if clock:
        print(f"timed up to size {clock['top']:,}, where one run took {span(clock['last'])}. Stopped there because {clock['stop']}")
        if a.real:
            later = project(clock, a.real) if a.real > clock["top"] else clock["last"]
        if a.real and a.real > clock["top"]:
            print(f"ESTIMATE: one run at size {a.real:,} would take about {duration(later)} on this machine")
    print()
    bad, check = j.show()
    cost = max([later or 0] + [f["cost"] for f in j.found if f["bad"] or not bad])
    if leaks and "each" not in leaks and "maybe" not in leaks and leaks.get("calls"):
        extra.append(f"memory held steady over {leaks['calls']} repeated calls")
    for x in extra + [short] * bool(short):
        print(f"note     {x}")
    if bad:
        print(f"\nGROWS BADLY: {bad} problem(s), {check} to check.")
        return 1, cost, later
    if j.unseen:
        print("\nNOT SETTLED: time grows faster than anything counted. Find the cause before calling this safe.")
        return 2, cost, later
    if short:
        print("\nNOT SETTLED: nothing bad at the smaller sizes, but the largest wasn't measured.")
        return 2, cost, later
    if runs and all(r.get("q") and not r["rows"] and all(re.match(r"\s*(select|with)\b", q[0], re.I) for q in r["q"]) for r in runs if not a.files) and not a.files:
        print("\nNOT SETTLED: every query came back empty at every size, so the work on the rows never ran. Check that setup(n) makes rows this operation finds.")
        return 2, cost, later
    print(f"\nNO BAD GROWTH FOUND from size {sizes[0]:,} to {sizes[-1]:,}" + (" in the counts" if a.counts_only else "") + (f", {check} to check" if check else "")
          + ". This covers one operation with this data only.")
    return 0, cost, later


def main():
    ap = argparse.ArgumentParser(description=__doc__, epilog=HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario", nargs="?", help="Python file with setup(n) and run(state)")
    ap.add_argument("--sizes", nargs="+", type=int, default=[50, 150, 450, 1350], help="at least 3, spread 8 times or more (default: 50 150 450 1350)")
    ap.add_argument("--real", type=int, metavar="N", help="the size production will reach; estimates each count there, and times up to it")
    ap.add_argument("--only", action="append", default=[], metavar="NAME", help="check only this operation, such as search for run_search; repeat")
    ap.add_argument("--max", action="append", default=[], metavar="NAME=N", help="a limit at any size, such as queries=10")
    ap.add_argument("--from", dest="files", action="append", default=[], metavar="N=FILE", help="read a query log or JSON counters for size N; repeat")
    ap.add_argument("--counts-only", action="store_true", help="skip memory, time and the leak check. Quicker, but can miss work hidden inside one line")
    ap.add_argument("--data", action="append", default=[], metavar="PATH", help="ignored file or folder the code needs; repeat")
    ap.add_argument("--python", metavar="PATH", help="Python that has the project's packages. Default: the active virtual environment, else .venv, else this Python")
    ap.add_argument("--timeout", type=int, default=120, help="seconds for each run (default: 120)")
    Safety.options(ap)
    a = ap.parse_args()
    if bool(a.scenario) == bool(a.files):
        raise Stop("give a scenario file, or --from N=FILE for each size")
    if a.files:
        a.sizes = []
        for x in a.files:
            n, _, f = x.partition("=")
            if not n.isdigit() or not f:
                raise Stop(f"--from needs SIZE=FILE, got {x!r}")
            a.sizes.append(int(n))
        if len(set(a.sizes)) < len(a.sizes):
            raise Stop("the same size is given twice")
        a.files = [x.partition("=")[2] for _, x in sorted(zip(a.sizes, a.files))]
    a.sizes = sorted(set(a.sizes))
    if len(a.sizes) < 3 or a.sizes[0] < 2 or a.sizes[-1] < 8 * a.sizes[0]:
        raise Stop("need at least 3 sizes of 2 or more, with the largest at least 8 times the smallest")
    if a.timeout < 1 or a.real is not None and a.real < 1:
        raise Stop("--timeout and --real must be above 0")
    if a.files:
        runs = [from_file(f) for f in a.files]
        keys = [{k for k in r if k != "q"} for r in runs]
        if any(k != keys[0] for k in keys):
            raise Stop("the files don't all hold the same counters")
        for r in runs:
            r["custom"] = [k for k in r if k != "q" and k not in ROW]
            r["plans"] = {}
        if not any(r[k] for r in runs for k in keys[0]):
            raise Stop("every counter is 0, so nothing was checked")
        return report(a, Path.cwd(), a.sizes, runs, {}, None, None, [], None, None)[0]
    a.python = own_python(a.python, Path.cwd(), stop)
    with Safety(".", a, fail=stop).temp("growth-") as t:
        run = Runner(a, t)
        start = run(a.sizes[0], "count")
        if start.get("error") and (start["stage"] != "run" or "ops" not in start):
            raise setup_failed(start, a.sizes[0], True, a.python)
        ops = start["ops"]
        unknown = [x for x in a.only if x not in ops and f"run_{x}" not in ops]
        if unknown:
            raise Stop(f"no operation called {', '.join(unknown)}. Found: {', '.join(ops)}")
        chosen = [o for o in ops if not a.only or o in a.only or o[4:] in a.only]
        codes = {}
        for op in chosen:
            if len(chosen) > 1:
                print(f"{'' if op == chosen[0] else chr(10)}=== {op[4:] or op} ===", flush=True)
            try:
                codes[op] = report(a, run.root, *measure(run, a, op, start))
            except Stop as e:
                if len(chosen) == 1:
                    raise
                print(f"could not check: {e}")
                codes[op] = 2, 0, None
    if len(chosen) > 1:
        words = {0: "no bad growth found", 1: "grows badly", 2: "not settled"}
        print("\n=== all operations, costliest first ===")
        for op in sorted(codes, key=lambda o: ([1, 2, 0].index(codes[o][0]), -codes[o][1])):
            code, _, t = codes[op]
            print(f"{words[code]:<20} {op[4:] or op}" + (f"  (about {duration(t)} at size {a.real:,})" if t else ""))
    found = {c[0] for c in codes.values()}
    if 1 in found and spoiled_by(run.safe, *run.heard):
        return 2
    return 1 if 1 in found else 2 if 2 in found else 0


def cli():
    try:
        return main()
    except KeyboardInterrupt:
        print("stopped before finishing", file=sys.stderr)
    except Exception as e:  # an unexpected crash must not look like a finding
        print(f"error: {e if isinstance(e, Stop) else repr(e)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(cli())
