#!/usr/bin/env python3
"""Run thousands of awkward inputs through your code, check rules that must always hold,
and shrink every failure to its smallest input. Standard library only.

The spec is a Python file that does `import breakit as b` and states the rules.
It runs in a temporary copy of the current folder.

Exit 0: every rule held on every case. 1: a rule broke. 2: could not check."""
import argparse
import ast
import base64
import builtins
import bisect
import collections
import copy
import datetime as dt
import decimal
import dis
import hashlib
import inspect
import json
import math
import os
import random
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tokenize
import traceback
import unicodedata
import types
import zlib
from pathlib import Path

JS_SAFE = 2 ** 53 - 1


class Discard(Exception):
    """This input does not suit the property."""


class Stop(Exception):
    """The spec or set-up is wrong, so the property cannot be checked."""


class Wrong(Exception):
    def __init__(self, label, detail="", raised=None):
        super().__init__(label)
        self.label, self.detail, self.raised = label, detail, raised


class Refused(Exception):
    """The code turned the input down with a listed error, so the rule was not exercised."""


# ---------------------------------------------------------------- generators
# Every generator writes what it picked to a flat list of numbers, 0 being simplest.
# Shrinking edits that list and replays it, so mapped and nested generators shrink too.

class Source:
    def __init__(self, rng=None, size=1.0, choices=None):
        self.rng, self.size, self.choices, self.at = rng, size, choices, 0
        self.rec, self.thrown, self.nest = [], 0, None

    @property
    def replay(self):
        return self.choices is not None

    def next(self):
        self.at += 1
        return self.choices[self.at - 1] if self.at <= len(self.choices) else 0

    def index(self, n, propose=None):
        """An int from 0 to n-1."""
        if self.replay:
            v = self.next()
            v = min(max(int(v), 0), n - 1) if isinstance(v, int) else 0
        else:
            v = propose() if propose else self.rng.randrange(n)
        self.rec.append(v)
        return v

    def integer(self, lo, hi, propose):
        base = 0 if (lo is None or lo <= 0) and (hi is None or hi >= 0) else lo if lo is not None and lo > 0 else hi
        if self.replay:
            c = self.next()
            c = abs(c) if isinstance(c, int) else 0
            v = base + (c + 1) // 2 if c % 2 else base - c // 2
        else:
            v = propose()
        v = v if lo is None else max(lo, v)
        v = v if hi is None else min(hi, v)
        self.rec.append(2 * (v - base) - 1 if v > base else 2 * (base - v))
        return v

    def real(self, propose, fix):
        v = self.next() if self.replay else propose()
        try:
            v = fix(float(v))
        except OverflowError:
            v = fix(0.0)
        self.rec.append(v)
        return v


class Gen:
    def __init__(self, draw):
        self.draw = draw

    def map(self, fn):
        return Gen(lambda s: fn(self.draw(s)))

    def then(self, fn):
        """fn gets the value and returns the next generator."""
        return Gen(lambda s: need_gen(fn(self.draw(s))).draw(s))

    def filter(self, ok):
        def draw(s):
            for _ in range(1 if s.replay else 10):
                mark = len(s.rec)
                v = self.draw(s)
                if ok(v):
                    return v
                del s.rec[mark:]
                s.thrown += 1
            s.thrown -= 1
            raise Discard()
        return Gen(draw)


def need_gen(g):
    if not isinstance(g, Gen):
        raise Stop(f"expected a generator such as b.ints(), got {g!r:.80}")
    return g


def just(value):
    return Gen(lambda s: copy.deepcopy(value))


def pick(options):
    options = list(options)
    if not options:
        raise Stop("b.pick needs at least one option")
    return Gen(lambda s: copy.deepcopy(options[s.index(len(options))]))


def one_of(*gens):
    gens = [need_gen(g) for g in gens]
    return Gen(lambda s: gens[s.index(len(gens))].draw(s))


def maybe(g):
    return one_of(just(None), g, g, g)


def bools():
    return pick([False, True])


INTS = [0, 1, -1, 2, 7, 9, 10, 11, 99, 100, 101, 127, 128, 255, 256, 999, 1000, 1001, 32767, 32768, 65535, 65536, 2 ** 31 - 1,
        2 ** 31, -2 ** 31, -2 ** 31 - 1, 2 ** 32, 2 ** 53 - 1, 2 ** 53, 2 ** 53 + 1, 2 ** 63 - 1, 2 ** 63, -2 ** 63, 2 ** 64, 10 ** 18, -10 ** 18, 10 ** 30,
        2 ** 64 - 1, 2 ** 64 + 1, 2 ** 1024, -2 ** 1024, 10 ** 309, 10 ** 400, -10 ** 400]


def ints(lo=None, hi=None, also=()):
    """also: thresholds named in the docs. Each is tried along with its neighbours."""
    if lo is not None and hi is not None and lo > hi:
        raise Stop(f"b.ints({lo}, {hi}): the low end is above the high end")
    edge = [v + d for v in list(also) + [x for x in (lo, hi) if x is not None] for d in (0, 1, -1)]
    inside = lambda v: (lo is None or v >= lo) and (hi is None or v <= hi)
    edge = [v for v in edge if inside(v)]
    common = [v for v in INTS if inside(v)]

    def propose(s):
        r, x = s.rng, s.rng.random()
        if edge and x < .12:
            return r.choice(edge)
        if common and x < .3:
            return r.choice(common)
        if lo is not None and hi is not None and x < .7:
            return r.randint(lo, hi)
        v = r.randint(0, 12) if x < .76 else r.getrandbits(r.randint(4, 8 + int(56 * s.size)))
        v = -v if r.random() < .4 else v
        return v if inside(v) else lo + abs(v) if lo is not None else hi - abs(v)
    return Gen(lambda s: s.integer(lo, hi, lambda: propose(s)))


REALS = [0.0, -0.0, 1.0, -1.0, 0.5, 0.1, 0.2, 0.3, 1.005, 2.675, 1 / 3, 1e-9, 5e-324, 2.2e-308, 1e16, 1e22, 2.0 ** 53, 1.7976931348623157e308,
         -1.7976931348623157e308, 0.9999999999999999, 1.0000000000000002, 99.995, 1e-5, 123456.789]


def floats(lo=None, hi=None, nan=False, inf=False, also=()):
    odd = ([math.nan] if nan else []) + ([math.inf, -math.inf] if inf else [])
    ends = [float(x) for x in list(also) + [lo, hi] if x is not None]
    if hasattr(math, "nextafter"):
        ends += [math.nextafter(e, d) for e in ends for d in (math.inf, -math.inf)]

    def fix(v):
        if math.isnan(v):
            return v if nan else fix(0.0)
        if math.isinf(v) and inf:
            return v
        v = max(min(v, sys.float_info.max), -sys.float_info.max)
        v = v if lo is None else max(float(lo), v)
        return v if hi is None else min(float(hi), v)

    def propose(s):
        r, x = s.rng, s.rng.random()
        if odd and x < .12:
            return r.choice(odd)
        if ends and x < .3:
            return r.choice(ends)
        if x < .45:
            return r.choice(REALS)
        if lo is not None and hi is not None and x < .8:
            return r.uniform(lo, hi)
        if x < .7:
            return round(r.uniform(-100, 100), r.randint(0, 3))
        return r.choice((1, -1)) * r.random() * 10.0 ** r.randint(-12, int(3 + 15 * s.size))
    return Gen(lambda s: s.real(lambda: propose(s), fix))


def decimals(lo=None, hi=None, places=2):
    unit = decimal.Decimal(1).scaleb(-places)
    scale = lambda v: None if v is None else int(decimal.Decimal(str(v)) / unit)
    return ints(scale(lo), scale(hi)).map(lambda n: n * unit)


WORDS = ["", " ", "  ", "\t", "\n", "\r\n", "\u00a0", "\u200b", "\ufeff", "\u2028", "\x00", "0", "-1", "1e5", "007", "null", "None", "true", "NaN",
         "'", '"', "\\", "%s", "%", "{}", "../", "<b>", "&amp;", "a,b", "a b", " a ", "a\nb", "=", "/", ";", "--", "#", "e\u0301", "\u00e9", "\u0130", "\u0131",
         "\u00df", "\ufb01", "\u01c4", "\u0645\u0631\u062d\u0628\u0627", "\u05e9\u05dc\u05d5\u05dd", "\u202eabc", "\U0001f468\u200d\U0001f469\u200d\U0001f467",
         "\U0001f1ee\U0001f1f3", "\U0001f44d\U0001f3fd", "\U0001d4b3", "\uff11\uff12", "\u0663", "\u00b2", "\u4e2d\u6587", "\u0301", "\u0928\u093f"]
_EASY = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ "
_ASCII = _EASY + "".join(c for c in map(chr, range(128)) if c not in _EASY)
_RANK = {c: i for i, c in enumerate(_ASCII)}


def _string(propose, alphabet, lo, hi, surrogates=False):
    rank = {c: i for i, c in reversed(list(enumerate(alphabet)))} if alphabet else None

    def code(c):
        return rank[c] if rank else _RANK.get(c, ord(c))

    def char(n):
        if rank:
            return alphabet[min(n, len(alphabet) - 1)]
        if n > 0x10FFFF or (0xD800 <= n <= 0xDFFF and not surrogates):
            return "a"
        return _ASCII[n] if n < 128 else chr(n)

    def draw(s):
        if not s.replay:
            v = propose(s)
            v = v if hi is None else v[:hi]
            while len(v) < lo:
                v += s.rng.choice(alphabet or _EASY)
            for c in v:
                s.rec += [1, code(c)]
            s.rec.append(0)
            return v
        out = []
        while True:
            more = s.next()
            if (hi is not None and len(out) >= hi) or (not more and len(out) >= lo):
                s.rec.append(0)
                return "".join(out)
            n = s.next()
            out.append(char(abs(n) if isinstance(n, int) else 0))
            s.rec += [1, code(out[-1])]
    return Gen(draw)


def _length(s, lo, hi, long):
    r, x = s.rng, s.rng.random()
    if hi is not None and x < .08:
        return min(hi, long)
    if x < .15:
        return lo
    n = r.randint(1, 3) if x < .4 else r.randint(1, 3 + int(12 * s.size)) if x < .97 else r.randint(20, 20 + int(long * s.size))
    return max(lo, n if hi is None else min(n, hi))


def text(alphabet=None, min=0, max=None, surrogates=False):
    """alphabet: a string of the only characters allowed. Leave out for any Unicode."""
    if alphabet is not None and not alphabet:
        raise Stop("b.text: the alphabet is empty")

    def propose(s):
        r, n = s.rng, _length(s, min, max, 5000)
        if alphabet:
            c = r.choice(alphabet)
            return c * n if r.random() < .1 else "".join(r.choice(alphabet) for _ in range(n))
        x = r.random()
        if surrogates and x < .1:
            return r.choice(["\ud800", "a\udfff", "\udc00\ud800"])
        if x < .3:
            return r.choice(WORDS)
        if x < .5 or n > 100:
            return (r.choice(WORDS) or "a") * n if x < .35 else "".join(r.choice(_EASY) for _ in range(n))
        if x < .6:
            return "".join(chr(r.choice([r.randint(0, 255), r.randint(256, 0xD7FF), r.randint(0xE000, 0x1FFFF)])) for _ in range(n))
        return "".join(r.choice(WORDS) if r.random() < .4 else r.choice(_ASCII) for _ in range(n))
    return _string(propose, alphabet, min, max, surrogates)


def near(examples, edits=3):
    """Valid examples, some left alone and some damaged. Good for parsers."""
    examples = list(examples)
    if not examples or not all(isinstance(e, str) for e in examples):
        raise Stop("b.near needs a list of example strings")

    def propose(s):
        r = s.rng
        v = r.choice(examples)
        for _ in range(r.randint(0, edits)):
            i, j = sorted((r.randint(0, len(v)), r.randint(0, len(v))))
            other = r.choice(examples)
            v = r.choice([v[:i] + v[i + 1:], v[:i] + v[j:], v[:j] + v[i:], v[:i] + r.choice(WORDS) + v[i:], v[:i] + r.choice(_ASCII) + v[i + 1:],
                          v[:i] + other[r.randint(0, len(other)):], v[:i]])
        return v
    return _string(propose, None, 0, None)


def binary(min=0, max=None):
    return lists(ints(0, 255), min, max).map(bytes)


def lists(g, min=0, max=None, unique=False):
    need_gen(g)

    def draw(s):
        out, seen, spans = [], set(), []
        if not s.replay:
            want = _length(s, min, max, 300) if s.nest is None else 1 if s.nest["thin"] else s.rng.randint(0, 4)
            want = builtins.max(min, want if max is None else builtins.min(want, max))
            tries = want * 3 + 10
        while True:
            if s.replay:
                more = s.next()
                stop = (max is not None and len(out) >= max) or (not more and (len(out) >= min or s.at > len(s.choices)))
                if stop and len(out) < min and not unique:
                    stop = False
            else:
                tries -= 1
                stop = len(out) >= want or tries < 0
            if stop:
                s.rec.append(0)
                break
            mark = len(s.rec)
            s.rec.append(1)
            if spans and not unique and not s.replay and s.rng.random() < .15:
                again = Source(choices=s.rng.choice(spans))
                v = g.draw(again)
                s.rec += again.rec
            else:
                v = g.draw(s)
            if unique:
                k = repr(v)
                if k in seen:
                    del s.rec[mark:]
                    continue
                seen.add(k)
            spans.append(s.rec[mark + 1:])
            out.append(v)
        if len(out) < min:
            raise Discard()
        return out
    return Gen(draw)


def tuples(*gens):
    gens = [need_gen(g) for g in gens]
    return Gen(lambda s: tuple([g.draw(s) for g in gens]))


def build(fn, *gens):
    return tuples(*gens).map(lambda a: fn(*a))


def record(**gens):
    for g in gens.values():
        need_gen(g)
    return Gen(lambda s: {k: g.draw(s) for k, g in gens.items()})


def dicts(keys, values, min=0, max=None):
    g = lists(tuples(keys, values), min, max).map(dict)
    return g.filter(lambda d: len(d) >= min) if min else g


def nested(leaf, branch, max_depth=100):
    """branch gets a generator for the children, as in b.nested(b.ints(), b.lists)."""
    need_gen(leaf)

    def at(level):
        def draw(s):
            top = level == 0
            if top:
                outer = s.nest
                if not s.replay:
                    deep = s.rng.random() < .1 and max_depth > 5
                    s.nest = {"thin": deep, "to": s.rng.randint(5, max_depth) if deep else s.rng.randint(0, builtins.min(4, max_depth)), "left": 60}
            try:
                def go():
                    s.nest["left"] -= 1
                    return int(level < s.nest["to"] and s.nest["left"] > 0 and (s.nest["thin"] or top or s.rng.random() < .6))
                if level >= max_depth or not s.index(2, go):
                    return leaf.draw(s)
                return need_gen(branch(at(level + 1))).draw(s)
            finally:
                if top:
                    s.nest = outer
        return Gen(draw)
    return at(0)


def json_values(max_depth=100):
    return nested(one_of(just(None), bools(), ints(), floats(), text()), lambda c: one_of(lists(c), dicts(text(), c)), max_depth)


DAYS = [dt.date(*d) for d in [(2000, 2, 29), (2024, 2, 28), (2024, 2, 29), (2024, 3, 1), (2023, 2, 28), (2023, 3, 1), (1900, 2, 28), (1900, 3, 1), (2100, 2, 28),
        (2100, 3, 1), (2023, 12, 31), (2024, 1, 1), (2024, 12, 31), (2025, 1, 1), (2020, 12, 31), (2021, 1, 3), (1970, 1, 1), (1969, 12, 31), (2038, 1, 19),
        (2024, 1, 31), (2024, 4, 30), (2024, 3, 10), (2024, 11, 3), (2024, 3, 31), (2024, 10, 27)]]


def dates(lo=dt.date(1900, 1, 1), hi=dt.date(2100, 12, 31)):
    base = dt.date(2000, 1, 1).toordinal()
    a, z = lo.toordinal() - base, hi.toordinal() - base
    if a > z:
        raise Stop("b.dates: the first date is after the last")
    good = [d.toordinal() - base for d in DAYS if lo <= d <= hi] + [a, z]
    propose = lambda s: s.rng.choice(good) if s.rng.random() < .5 else s.rng.randint(a, z)
    return Gen(lambda s: dt.date.fromordinal(base + s.integer(a, z, lambda: propose(s))))


def datetimes(lo=dt.date(1900, 1, 1), hi=dt.date(2100, 12, 31), zone=None):
    """zone: a name such as 'America/New_York'. Values then cluster around its clock changes."""
    micro = lambda s: s.integer(0, 999999, lambda: s.rng.choice([0, 0, 0, 1, 500000, 999999, s.rng.randint(0, 999999)]))
    if zone is None:
        day = dates(lo, hi)

        def draw(s):
            d = day.draw(s)
            sec = s.integer(0, 86399, lambda: s.rng.choice([0, 1, 3600, 7200, 9000, 43200, 86399, s.rng.randint(0, 86399)]))
            return dt.datetime(d.year, d.month, d.day) + dt.timedelta(seconds=sec, microseconds=micro(s))
        return Gen(draw)
    try:
        import zoneinfo
        tz = zoneinfo.ZoneInfo(zone)
    except ImportError:
        raise Stop("b.datetimes(zone=...) needs Python 3.9 or newer")
    except Exception:
        raise Stop(f"no time zone data for {zone!r}")
    epoch, utc = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc), dt.timezone.utc
    a = int((dt.datetime(lo.year, lo.month, lo.day, tzinfo=utc) - epoch).total_seconds())
    z = int((dt.datetime(hi.year, hi.month, hi.day, tzinfo=utc) - epoch).total_seconds()) + 86399
    offset = lambda n: (epoch + dt.timedelta(seconds=n)).astimezone(tz).utcoffset()
    cache = {}

    def changes(year):
        if year not in cache:
            start = int((dt.datetime(year, 1, 1, tzinfo=utc) - epoch).total_seconds())
            cache[year] = found = []
            for d in range(start, start + 366 * 86400, 86400):
                if offset(d) != offset(d + 86400):
                    x, y = d, d + 86400
                    while y - x > 1:
                        m = (x + y) // 2
                        x, y = (m, y) if offset(m) == offset(d) else (x, m)
                    found.append(y)
        return cache[year]

    def propose(s):
        r = s.rng
        near_change = changes(r.randint(max(lo.year, 1970), min(hi.year, 2036))) if r.random() < .5 and lo.year <= 2036 and hi.year >= 1970 else []
        return r.choice(near_change) + r.choice([0, -1, 1, 1800, -1800, 3600, -3600, 86400, -86400]) if near_change else r.randint(a, z)
    return Gen(lambda s: (epoch + dt.timedelta(seconds=s.integer(a, z, lambda: propose(s)), microseconds=micro(s))).astimezone(tz))


# ---------------------------------------------------------------- calling the code

STATE = types.SimpleNamespace(props=[], tags=[], remote=False, wrapped=[], phase=lambda p: None, commands={}, spoil=None, target=None, first={}, calls=0)


def wire(v):
    """Shape a value for JSON."""
    if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
        return {"$float": "NaN" if v != v else "Infinity" if v > 0 else "-Infinity"}
    if isinstance(v, (bytes, bytearray)):
        return {"$bytes": base64.b64encode(v).decode()}
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (set, frozenset)):
        return sorted((wire(x) for x in v), key=repr)
    if isinstance(v, (list, tuple)):
        return [wire(x) for x in v]
    if isinstance(v, dict):
        return {k: wire(x) for k, x in v.items()}
    return v


def unwire(v):
    if isinstance(v, list):
        return [unwire(x) for x in v]
    if isinstance(v, dict):
        if list(v) == ["$float"]:
            return float(v["$float"])
        if list(v) == ["$bytes"]:
            return base64.b64decode(v["$bytes"])
        return {k: unwire(x) for k, x in v.items()}
    return v


def plain(v):
    """What a value looks like after a trip through JSON."""
    return unwire(json.loads(json.dumps(wire(v))))


def _too_big(v):
    if isinstance(v, int):
        return abs(v) > JS_SAFE
    return any(map(_too_big, v.values() if isinstance(v, dict) else v)) if isinstance(v, (list, dict)) else False


class Remote:
    """One long-lived process that answers a JSON line for each JSON line."""

    def __init__(self, cmd):
        self.cmd, self.p, self.n = cmd, None, 0

    def start(self):
        STATE.phase("S")
        try:
            self.p = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as e:
            raise Stop(f"cannot start {' '.join(self.cmd)}: {e}")
        self.n = 0
        if self.ask({"id": 0, "ping": True}) is None:
            raise Stop(f"{' '.join(self.cmd)} exited (code {self.p.wait()}) before answering the first line")
        STATE.phase("P")

    def ask(self, msg):
        try:
            self.p.stdin.write(json.dumps(msg).encode() + b"\n")
            self.p.stdin.flush()
        except (BrokenPipeError, ConnectionResetError):
            return None
        while True:
            line = self.p.stdout.readline()
            if not line:
                return None
            try:
                d = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("id") == msg["id"] and not isinstance(d.get("id"), bool):
                return d

    def call(self, fn, args):
        if self.p is None:
            self.start()
        self.n += 1
        d = self.ask({"id": self.n, "fn": fn, "args": args})
        if d is None:
            code = self.p.wait()
            self.p = None
            raise type("ProcessDied", (Exception,), {})(f"the command exited with code {code}")
        if d.get("error"):
            e = type(str(d["error"]), (Exception,), {})(str(d.get("message", "")))
            e.at = str(d.get("at", ""))
            raise e
        return unwire(d.get("out"))


def command(cmd, fn=None, big_ints=False):
    """Call code in any language. Returns a function; its arguments are sent as JSON."""
    cmd = [cmd] if isinstance(cmd, str) else [str(c) for c in cmd]
    remote = STATE.commands.setdefault(tuple(cmd), Remote(cmd))

    def call(*args):
        STATE.remote = True
        try:
            sent = wire(list(args))
            json.dumps(sent)
        except (TypeError, ValueError) as e:
            raise Stop(f"this input cannot be sent as JSON: {e}")
        if not big_ints and _too_big(sent):
            raise Discard()
        return remote.call(fn, sent)
    call.__name__, call.is_command = fn or "command", True
    return call


def same(a, b, tol=0):
    """Equal, treating NaN as equal to NaN. tol allows for float rounding."""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if num(a) and num(b):
        if a == b or (a != a and b != b):
            return True
        try:
            return bool(tol) and math.isclose(a, b, rel_tol=tol, abs_tol=tol)
        except OverflowError:
            return False
    if type(a) is type(b) and isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(same(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k], tol) for k in a)
    try:
        return bool(a == b)
    except Exception:
        return repr(a) == repr(b)


def assume(ok):
    """Throw this case away unless ok."""
    if not ok:
        raise Discard()


def tag(label):
    """Count how many cases were of this sort."""
    STATE.tags.append(str(label))


class Spoiled(Exception):
    """Raised on purpose by --can-fail."""


def nudge(v):
    """A slightly wrong version of an answer."""
    if isinstance(v, bool):
        return not v
    if isinstance(v, (int, float, decimal.Decimal)):
        return 0 if v != v else v + 1 if v + 1 != v else v * 2 if abs(v) != math.inf else 0
    if isinstance(v, str):
        return v + "x"
    if isinstance(v, bytes):
        return v + b"x"
    if isinstance(v, (list, tuple)):
        return v[:-1] if v else type(v)([0])
    if isinstance(v, (set, frozenset)):
        return type(v)(list(v)[1:]) if v else type(v)([0])
    if isinstance(v, dict):
        return dict(list(v.items())[1:]) if v else {"x": 0}
    if isinstance(v, dt.date):
        return v + dt.timedelta(days=1) if v.year < 9999 else v - dt.timedelta(days=1)
    return 0 if v is None else None


def ruin(v):
    STATE.calls += 1
    if STATE.spoil == "none":
        return None
    if STATE.spoil == "stuck":
        return copy.deepcopy(STATE.first.setdefault("answer", v))
    if STATE.spoil == "nudge" or STATE.spoil == "flips" and STATE.calls % 2:
        return nudge(v)
    return v


def spoiled(fn):
    """fn with its answers damaged in the way STATE.spoil says."""
    def call(*args, **kw):
        if STATE.spoil == "raises":
            raise Spoiled("spoiled on purpose")
        try:
            out = fn(*args, **kw)
        except Exception:
            if STATE.spoil == "accepts":
                return None
            raise
        if inspect.isawaitable(out):
            async def wait():
                return ruin(await out)
            return wait()
        return iter(ruin(list(out)) or []) if isinstance(out, collections.abc.Iterator) else ruin(out)
    return call


def run(fn, *args):
    """Call fn on copies of args, wait for async results and use up iterators."""
    try:
        args = copy.deepcopy(args)
    except Exception:
        pass
    real = fn
    if STATE.spoil and fn is STATE.target:
        fn = spoiled(fn)
    try:
        out = fn(*args)
    except TypeError as e:
        if e.__traceback__.tb_next is None:
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                raise e
            try:
                sig.bind(*args)
            except TypeError as bad:
                raise Stop(f"{getattr(fn, '__name__', fn)} cannot take these arguments: {bad}")
        raise
    if inspect.isawaitable(out):
        async def wait():
            return await out
        STATE.wrapped.append(id(real))
        import asyncio  # slow to load, and few specs need it
        out = asyncio.run(wait())
    if isinstance(out, collections.abc.Iterator):
        STATE.wrapped.append(id(real))
        out = list(out)
    return out


# ---------------------------------------------------------------- properties

class Prop:
    def __init__(self, kind, name, gens, body, allow=(), counts_refusals=False, bound=None):
        gens = list(gens) if isinstance(gens, (list, tuple)) else [gens]
        self.kind, self.name, self.gens, self.body = kind, str(name), [need_gen(g) for g in gens], body
        self.allow, self.counts_refusals, self.bound = allow, counts_refusals, bound
        self.line = sys._getframe(2).f_lineno
        given = sys._getframe(1).f_locals
        self.roles = {r: given[r] for r in ("fn", "there", "back", "slow") if r in given}
        if self.name in [p.name for p in STATE.props]:
            raise Stop(f"two properties are called {self.name!r}")
        if not gens:
            raise Stop(f"{self.name!r} has no generator")
        STATE.props.append(self)


def _allow(allow):
    allow = tuple(allow) if isinstance(allow, (list, tuple, set)) else (allow,)
    for a in allow:
        if a in (Exception, BaseException, "Exception", "Error", "BaseException"):
            raise Stop("allow= must list the errors the docs promise. Allowing every error hides every crash")
        if not isinstance(a, str) and not (isinstance(a, type) and issubclass(a, BaseException)):
            raise Stop(f"allow= takes error classes or names, not {a!r}")
    return allow


def _allowed(e, allow):
    if isinstance(e, (Stop, Discard)):
        return False
    return any(type(e).__name__ == a if isinstance(a, str) else isinstance(e, a) for a in allow)


def _try(fn, args, allow):
    """(True, result) or (False, error name) for a listed error."""
    try:
        return True, run(fn, *args)
    except BaseException as e:
        if _allowed(e, allow):
            return False, type(e).__name__
        raise


def _same(a, b, tol=0):
    return same(plain(a), plain(b), tol) if STATE.remote else same(a, b, tol)


def _repr(v):
    try:
        return repr(v)
    except Exception:
        return f"<{type(v).__name__} that cannot be printed>"


def _show(v, n=300):
    s = literal(v)[0]
    return s if len(s) <= n else f"{s[:n]}... ({len(s)} characters)"


def never_crashes(name, gens, fn, allow=()):
    allow = _allow(allow)
    return Prop("never_crashes", name, gens, lambda *a: _try(fn, a, allow), allow, True)


def rejects(name, gens, fn, error):
    """Every input is one the docs call invalid, so fn must raise error."""
    error = _allow(error)

    def body(*a):
        ok, out = _try(fn, a, error)
        if ok:
            raise Wrong("accepted an input it should reject", f"returned {_show(out)}")
        return ok, out
    return Prop("rejects", name, gens, body, error, True)


def round_trip(name, gen, there, back, allow=(), tol=0):
    allow = _allow(allow)

    def body(v):
        ok, packed = _try(there, (v,), allow)
        if not ok:
            raise Refused(packed)
        ok, out = _try(back, (packed,), allow)
        if not ok:
            raise Wrong("could not read back its own output", f"output was {_show(packed)}, reading it raised {out}", out)
        if not _same(out, v, tol):
            raise Wrong("came back different", f"in between: {_show(packed)}\ncame back:  {_show(out)}")
        return True, packed
    return Prop("round_trip", name, gen, body, allow)


def within(name, gens, fn, lo=None, hi=None, allow=()):
    """lo and hi: numbers, or functions of the inputs."""
    if lo is None and hi is None:
        raise Stop(f"{name!r}: give lo, hi or both")
    allow = _allow(allow)

    def body(*a):
        ok, out = _try(fn, a, allow)
        if not ok:
            raise Refused(out)
        low, high = (f(*copy.deepcopy(a)) if callable(f) else f for f in (lo, hi))
        try:
            bad = "not a number" if out != out else "below the limit" if low is not None and out < low else "above the limit" if high is not None and out > high else ""
        except TypeError:
            bad = "not a number"
        if bad:
            raise Wrong(bad, f"got {_show(out)}, allowed {'' if low is None else f'from {_show(low)} '}{'' if high is None else f'up to {_show(high)}'}")
        return True, out
    return Prop("within", name, gens, body, allow, bound=[r for r, f in (("lo", lo), ("hi", hi)) if callable(f)])


def _compare(what, x, y, tol):
    (ok1, a), (ok2, b) = x, y
    if ok1 != ok2:
        raise Wrong(f"{what}: one raised and the other did not", f"first: {_show(a) if ok1 else a}\nsecond: {_show(b) if ok2 else b}", b if ok1 else a)
    if ok1 and not _same(a, b, tol):
        hint = "\nboth are floats: if this is only rounding, set tol= or generate a narrower range" if isinstance(a, float) and isinstance(b, float) else ""
        raise Wrong(f"{what}: results differ", f"first:  {_show(a)}\nsecond: {_show(b)}{hint}")


def order_free(name, gens, fn, allow=(), tol=1e-9):
    """Shuffles the first argument, which must be a list."""
    allow, gens = _allow(allow), list(gens) if isinstance(gens, (list, tuple)) else [gens]
    first = need_gen(gens[0])

    def pair(s):
        v = first.draw(s)
        if not isinstance(v, list):
            raise Stop(f"{name!r}: the first argument must be a list")
        left, out = list(range(len(v))), []
        while left:
            out.append(v[left.pop(s.index(len(left)))])
        if repr(out) == repr(v):
            raise Discard()
        return v, out

    def body(both, *rest):
        a, b = _try(fn, (both[0], *rest), allow), _try(fn, (both[1], *rest), allow)
        _compare("order changed the result", a, b, tol)
        return a
    return Prop("order_free", name, [Gen(pair)] + gens[1:], body, allow, True)


def same_as(name, gens, fn, slow, allow=(), tol=1e-9):
    """slow: a simple version that is easy to trust."""
    allow = _allow(allow)
    if slow is fn:
        raise Stop(f"{name!r} compares the code with itself")

    def body(*a):
        x = _try(fn, a, allow)
        STATE.phase("M")
        try:
            y = _try(slow, a, allow)
        except (Stop, Discard):
            raise
        except Exception as e:
            raise Stop(f"the simple version raised {type(e).__name__}: {e} on {_show(a)}")
        _compare("code and simple version disagree", x, y, tol)
        return x
    return Prop("same_as", name, gens, body, allow, True)


def idempotent(name, gen, fn, allow=(), tol=0):
    allow = _allow(allow)

    def body(v):
        ok, once = _try(fn, (v,), allow)
        if not ok:
            raise Refused(once)
        ok, twice = _try(fn, (once,), allow)
        if not ok:
            raise Wrong("refused its own output", f"once: {_show(once)}, then raised {twice}", twice)
        if not _same(once, twice, tol):
            raise Wrong("running it again changed the result", f"once:  {_show(once)}\ntwice: {_show(twice)}")
        return True, once
    return Prop("idempotent", name, gen, body, allow)


def keeps_input(name, gens, fn, allow=()):
    """fn must not change the objects it is given."""
    allow = _allow(allow)

    def body(*a):
        before = copy.deepcopy(a)
        try:
            out = fn(*a)
            if isinstance(out, collections.abc.Iterator):
                out = list(out)
        except BaseException as e:
            if not _allowed(e, allow):
                raise
            out = type(e).__name__
        if STATE.spoil:
            a = tuple(nudge(x) if isinstance(x, (list, dict, set)) else x for x in a)
        if not same(before, a):
            raise Wrong("changed its input", f"before: {_show(before)}\nafter:  {_show(a)}")
        return True, out
    return Prop("keeps_input", name, gens, body, allow)


def prop(*gens, name=None, allow=()):
    """Decorator for any other rule. Assert inside; return the result so its variety can be counted."""
    allow = _allow(allow)

    def wrap(fn):
        def body(*a):
            try:
                return True, fn(*a)
            except BaseException as e:
                if _allowed(e, allow):
                    raise Refused(type(e).__name__)
                raise
        Prop("prop", name or fn.__name__, gens, body, allow, bound=fn.__name__)
        return fn
    return wrap


def explore(start, spec, root):
    """What a property reaches: (does it assert, [[(holder, name)...], function] for each project function it calls)."""
    asserts, found, seen, todo = False, {}, set(), [(f, True) for f in start]
    beside = os.path.dirname(spec)
    while todo and len(seen) < 500:
        fn, ours = todo.pop()
        fn = inspect.unwrap(fn)
        if id(fn) in seen or not isinstance(fn, types.FunctionType) or getattr(fn, "is_command", False):
            continue
        seen.add(id(fn))
        codes, names = [fn.__code__], set()
        for c in codes:
            codes += [x for x in c.co_consts if isinstance(x, types.CodeType)]
            names |= set(c.co_names)
            if any(i.opname == "LOAD_ASSERTION_ERROR" or "AssertionError" in str(i.argrepr) or ours and i.opname == "RAISE_VARARGS" for i in dis.get_instructions(c)):
                asserts = True
        asserts = asserts or ours and any("assert" in n.lower() for n in names)
        for n in names & set(fn.__globals__):
            v = fn.__globals__[n]
            spots = [(v, m, getattr(v, m, None)) for m in names if hasattr(v, m)] if isinstance(v, types.ModuleType) else [(fn.__globals__, n, v)]
            for holder, m, v in spots:
                if not callable(v) or isinstance(v, (type, Gen)):
                    continue
                file = os.path.realpath(getattr(getattr(inspect.unwrap(v), "__code__", None), "co_filename", "") or "")
                helper = file == spec or os.path.dirname(file) == beside != root
                if file.startswith(root + os.sep) or helper:
                    todo.append((v, ours and helper))
                if ours and not helper and (file.startswith(root + os.sep) or getattr(v, "is_command", False)):
                    spots_ = found.setdefault(id(v), ([], v))[0]
                    if not any(h is holder and k == m for h, k in spots_):
                        spots_.append((holder, m))
    return asserts, list(found.values())


# ---------------------------------------------------------------- writing values and tests as code

def _whole(v):
    """Long powers of 2 and 10, and their neighbours, in short form."""
    n = abs(v)
    if n >= 2 ** 53:
        bits, tens = n.bit_length(), int(n.bit_length() * 0.30103)
        near_ = [(abs(n - b ** k), n - b ** k, b, k) for b, k in [(2, bits - 1), (2, bits), (10, tens - 1), (10, tens), (10, tens + 1)] if k > 0]
        gap, d, b, k = min(near_)
        if gap <= 1000:
            d = d if v > 0 else -d
            return f"{'-' if v < 0 else ''}{b}**{k}" + (f" {'+' if d > 0 else '-'} {abs(d)}" if d else "")
    try:
        return repr(v)
    except ValueError:  # Python 3.11+ refuses to print very long ints
        return hex(v)


def literal(v):
    """(source text, whether it is real code)"""
    t = type(v)
    if v is None or t in (bool, bytes):
        return repr(v), True
    if t is int:
        return _whole(v), True
    if t is float:
        return (repr(v) if math.isfinite(v) else f"float('{v}')"), True
    if t is str:
        for n in (1, 2):
            if len(v) > 40 and v == v[:n] * (len(v) // n):
                return f"{ascii(v[:n])} * {len(v) // n}", True
        return ascii(v), True
    if t in (list, tuple, set, frozenset):
        parts = [literal(x) for x in v]
        ok, body = all(p[1] for p in parts), ", ".join(p[0] for p in parts)
        if t is list:
            return f"[{body}]", ok
        if t is tuple:
            return f"({body}{',' if len(v) == 1 else ''})", ok
        return ((f"{{{body}}}" if v else "set()") if t is set else f"frozenset([{body}])"), ok
    if t is dict:
        parts = [(literal(k), literal(x)) for k, x in v.items()]
        return "{" + ", ".join(f"{k[0]}: {x[0]}" for k, x in parts) + "}", all(k[1] and x[1] for k, x in parts)
    if t is dt.datetime and v.tzinfo is not None and hasattr(v.tzinfo, "key"):
        bare = repr(v.replace(tzinfo=None, fold=0))[len("datetime."):-1]
        return f"dt.{bare}, tzinfo=zoneinfo.ZoneInfo({v.tzinfo.key!r}), fold={v.fold})", True
    if t in (dt.date, dt.datetime, dt.time, dt.timedelta):
        return repr(v).replace("datetime.", "dt."), getattr(v, "tzinfo", None) is None
    if t is decimal.Decimal:
        return f"decimal.{v!r}", True
    if hasattr(t, "__dataclass_fields__"):
        parts = [(k, literal(getattr(v, k))) for k, f in t.__dataclass_fields__.items() if f.init]
        return f"{t.__name__}({', '.join(f'{k}={x[0]}' for k, x in parts)})", all(x[1] for _, x in parts)
    return _repr(v), False


MINI_COMMAND = '''def command(cmd, fn=None, big_ints=False):
    def call(*args):
        lines = [{"id": 0, "ping": True}, {"id": 1, "fn": fn, "args": wire(list(args))}]
        p = subprocess.run([cmd] if isinstance(cmd, str) else cmd, input="".join(json.dumps(x) + "\\n" for x in lines),
                           stdout=subprocess.PIPE, universal_newlines=True, timeout=30)
        for line in p.stdout.splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("id") == 1:
                if d.get("error"):
                    raise type(d["error"], (Exception,), {})(d.get("message"))
                return unwire(d.get("out"))
        raise type("ProcessDied", (Exception,), {})("exit code %s" % p.returncode)
    return call
'''
MINI = {"assume": "def assume(ok):\n    if not ok:\n        raise unittest.SkipTest('input no longer fits')\n", "tag": "def tag(label):\n    pass\n",
        "command": MINI_COMMAND}
MODS = {"json": "json", "math": "math", "base64": "base64", "decimal": "decimal", "subprocess": "subprocess", "unittest": "unittest", "signal": "signal",
        "copy": "copy", "inspect": "inspect", "asyncio": "asyncio", "collections": "collections.abc", "zoneinfo": "zoneinfo"}
RUN_MINI = '''def run(fn, *args):
    out = fn(*copy.deepcopy(args))
    if inspect.isawaitable(out):
        async def wait():
            return await out
        out = asyncio.run(wait())
    return list(out) if isinstance(out, collections.abc.Iterator) else out
'''


def home(fn):
    """(module, name) that a function can be imported from, with no module for one defined in the spec, or None."""
    module, name = getattr(fn, "__module__", None), getattr(fn, "__qualname__", "")
    if not module or not name.isidentifier() or getattr(sys.modules.get(module), name, None) is not fn:
        return None
    return (None if module == "nobluff_spec" else module), name


class NoTest(Exception):
    """Why no test can be written."""


def make_test(p, values, fail, spec_path, seconds, remote, wrapped):
    """The parts of a test for this failure, for join_tests. Raises NoTest when one cannot be written."""
    src = Path(spec_path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    seg = lambda n: ast.get_source_segment(src, n)
    lits = [literal(v) for v in values]
    odd = next((v for v, (_, ok) in zip(values, lits) if not ok), None)
    if not all(ok for _, ok in lits):
        raise NoTest(f"the input holds a {type(odd).__name__} that can't be written as code")
    if sum(len(t) for t, _ in lits) > 4000:
        raise NoTest("the input is too long to print")
    nodes, uses = {}, set()
    taken = {getattr(x, "name", None) or getattr(x, "id", None) for n in tree.body for x in ast.walk(n)
             if isinstance(x, (ast.FunctionDef, ast.alias)) or isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
    named = {h: h + "_value" if h in taken else h for h in ("same", "plain", "run")}
    firm = {x for n in tree.body if not isinstance(n, (ast.For, ast.While)) for x in
            ([a.asname or a.name.split(".")[0] for a in n.names] if isinstance(n, (ast.Import, ast.ImportFrom)) else [n.name] if hasattr(n, "name")
             else [y.id for y in ast.walk(n) if isinstance(y, ast.Name) and isinstance(y.ctx, ast.Store)])}
    loose = ({x.id for x in ast.walk(tree) if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)} | {x.arg for x in ast.walk(tree) if isinstance(x, ast.arg)}) - firm
    loose |= {x.id for n in ast.walk(tree) if isinstance(n, (ast.For, ast.comprehension)) for x in ast.walk(n.target) if isinstance(x, ast.Name)}
    if p.kind != "prop":
        for n in ast.walk(tree):
            f = getattr(n, "func", None)
            if isinstance(n, ast.Call) and getattr(f, "attr", getattr(f, "id", "")) == p.kind and n.lineno <= p.line <= n.end_lineno:
                try:
                    nodes = inspect.signature(globals()[p.kind]).bind(*n.args, **{k.arg: k.value for k in n.keywords}).arguments
                except TypeError:
                    raise NoTest(f"the call to b.{p.kind} passes its arguments with * or **")
        if not nodes:
            raise NoTest(f"the call to b.{p.kind} was not found in the spec")
    fixed = {}  # a loop variable or a parameter in the spec means nothing in a test

    def role(r):
        n = nodes[r]
        if isinstance(n, ast.Name) and n.id in loose:
            found = home(p.roles.get(r))
            if not found:
                raise NoTest(f"{n.id!r} is a loop variable or a parameter in the spec, and its function can't be imported by name")
            module, name = found
            if module:
                fixed[name] = module
            uses.add(name)
            return name
        uses.update(x.id for x in ast.walk(n) if isinstance(x, ast.Name))
        t = seg(n)
        return f"({t})" if isinstance(n, ast.Lambda) else t

    def inline(n, args):
        """The body of a lambda with its arguments filled in, or None if that is not safe."""
        a, body = n.args, n.body
        params = [x.arg for x in a.args]
        if a.vararg or a.kwarg or a.kwonlyargs or a.defaults or getattr(a, "posonlyargs", None) or len(params) != len(args):
            return None
        swap, found = dict(zip(params, args)), []
        for x in ast.walk(body):
            if isinstance(x, (ast.Lambda, ast.JoinedStr)):
                return None
            if isinstance(x, ast.Name):
                if x.id in swap and isinstance(x.ctx, ast.Load):
                    found.append(x)
                elif x.id in swap or x.id in args:
                    return None
        raw, starts = src.encode(), [0]
        for line in src.splitlines(True):
            starts.append(starts[-1] + len(line.encode()))
        at = lambda line, col: starts[line - 1] + col
        out, end = b"", at(body.lineno, body.col_offset)
        for x in sorted(found, key=lambda x: (x.lineno, x.col_offset)):
            i = at(x.lineno, x.col_offset)
            out, end = out + raw[end:i] + swap[x.id].encode(), i + len(x.id.encode())
        text_ = (out + raw[end:at(body.end_lineno, body.end_col_offset)]).decode()
        return text_ if isinstance(body, (ast.Call, ast.Name, ast.Attribute, ast.Subscript, ast.Constant)) else f"({text_})"

    def call(r, args):
        n = nodes[r]
        short = inline(n, args.split(", ")) if isinstance(n, ast.Lambda) and r not in wrapped else None
        if short:
            uses.update(x.id for x in ast.walk(n.body) if isinstance(x, ast.Name))
            return short
        fn = role(r)
        return f"{named['run']}({fn}, {args})" if r in wrapped else f"{fn}({args})"

    def equal(a, b, tol=0):
        if remote:
            a, b = f"{named['plain']}({a})", f"{named['plain']}({b})"
        exact = "nan" not in "".join(t for t, _ in lits) and not (tol and re.search(r"\d\.\d|\de", fail.get("detail", "")))
        return f"assert {a} == {b}" if exact and not remote else f"assert {named['same']}({a}, {b}{f', {tol}' if tol else ''})"

    def catch(r, then):
        if not p.allow:
            return None
        if any(isinstance(a, str) for a in p.allow):
            names = [a if isinstance(a, str) else a.__name__ for a in p.allow]
            return ["except Exception as e:", f"    if type(e).__name__ not in {names!r}:", "        raise", f"    {then}"]
        n = nodes.get(r) if nodes else None
        if n is None:
            return ["except (%s):" % ", ".join(a.__name__ for a in p.allow), f"    {then}"] if all(a.__module__ == "builtins" for a in p.allow) else None
        role(r)
        kinds = ", ".join(seg(x) for x in n.elts) if isinstance(n, (ast.List, ast.Tuple, ast.Set)) else seg(n)
        return [f"except ({kinds}):" if "," in kinds else f"except {kinds}:", f"    {then}"]

    def guard(line, r="allow", then="return"):
        c = catch(r, then)
        return ["try:", f"    {line}"] + c if c else [line]

    names = ["value"] if len(values) == 1 else [f"arg{i + 1}" for i in range(len(values))]
    k, args = p.kind, ", ".join(names)
    setup = [f"{n} = {t}" for n, (t, _) in zip(names, lits)]
    if k == "never_crashes":
        body = guard(call("fn", args), then="pass")
    elif k == "rejects":
        body = guard(call("fn", args), "error") + ["raise AssertionError('accepted an input it should reject')"]
    elif k == "round_trip":
        body = guard(f"packed = {call('there', args)}") + [equal(call("back", "packed"), args, inspect.signature(round_trip).parameters["tol"].default)]
    elif k == "idempotent":
        body = guard(f"once = {call('fn', args)}") + [equal(call("fn", "once"), "once")]
    elif k == "within":
        body = guard(f"out = {call('fn', args)}")
        for r, op in (("lo", ">="), ("hi", "<=")):
            if r in nodes and not (isinstance(nodes[r], ast.Constant) and nodes[r].value is None):
                body.append(f"assert out {op} {call(r, args) if r in p.bound else role(r)}")
    elif k == "order_free":
        rest = "".join(f", {n}" for n in names[1:])
        setup[0] = f"items, shuffled = {lits[0][0]}"
        body = [equal(call("fn", f"items{rest}"), call("fn", f"shuffled{rest}"), 1e-9)]
    elif k == "same_as":
        body = [equal(call("fn", args), call("slow", args), 1e-9)]
    elif k == "keeps_input":
        body = [f"before = copy.deepcopy(({args},))"] + guard(call("fn", args), then="pass") + [f"assert ({args},) == before"]
    else:
        uses.add(p.bound)
        body = guard(f"{p.bound}({args})")
    if fail["kind"] == "hang":
        body = ["def late(*_):", "    raise TimeoutError('still running')", "signal.signal(signal.SIGALRM, late)", f"signal.alarm({max(1, math.ceil(seconds))})", "try:"] + \
               ["    " + b for b in body] + ["finally:", "    signal.alarm(0)"]

    top, alias, stars = {}, set(), []
    for n in tree.body:
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            if isinstance(n, ast.ImportFrom) and n.module == "breakit":
                continue
            for a in n.names:
                if a.name == "*":
                    stars.append(n)
                elif a.name == "breakit":
                    alias.add(a.asname or a.name)
                else:
                    top[(a.asname or a.name).split(".")[0]] = n
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            top[n.name] = n
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.Try, ast.If, ast.With)):
            for x in ast.walk(n):
                if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store):
                    top[x.id] = n
                elif isinstance(x, (ast.Import, ast.ImportFrom)):
                    for a in x.names:
                        top[(a.asname or a.name).split(".")[0]] = n
    for name, module in fixed.items():
        have = top.get(name)
        if have is None:
            node = ast.parse(f"from {module} import {name}").body[0]
            top[name], node.lineno = node, 0
        elif not isinstance(have, (ast.Import, ast.ImportFrom)):
            raise NoTest(f"the spec has another thing called {name!r}")
    code = "\n".join(setup + body)
    uses |= {x.id for x in ast.walk(ast.parse("def f():\n" + "\n".join("    " + c for c in code.splitlines()))) if isinstance(x, ast.Name)}
    params = {x.arg for x in ast.walk(tree) if isinstance(x, ast.arg)} | set(names)
    keep, todo = [], sorted(uses)
    helpers = set()
    for n in tree.body:
        if isinstance(n, ast.Expr) and "sys.path" in (seg(n) or ""):
            keep.append(n)
            todo += [x.id for x in ast.walk(n) if isinstance(x, ast.Name)]
    done = set()
    while todo:
        name = todo.pop()
        if name in done:
            continue
        done.add(name)
        n = top.get(name)
        if n is not None and n not in keep:
            keep.append(n)
            skip = n.decorator_list if isinstance(n, ast.FunctionDef) and n.name == p.bound else []
            for d in ast.iter_child_nodes(n):
                if d not in skip:
                    todo += [x.id for x in ast.walk(d) if isinstance(x, ast.Name)]
        elif n is None and name not in alias | params and not hasattr(builtins, name):
            helpers.add(name)
            keep += [n for n in stars if n not in keep]
    keep.sort(key=lambda n: n.lineno)
    if p.kind == "prop":
        codes = [getattr(inspect.unwrap(p.roles["fn"]), "__code__", None)] if "fn" in p.roles else []
        asked = set()
        for c in filter(None, codes):
            codes += [x for x in c.co_consts if isinstance(x, types.CodeType)]
            asked |= set(c.co_names)
    else:
        asked = {x.id for r in p.roles for x in ast.walk(nodes[r]) if isinstance(x, ast.Name)} - set(fixed)
    lost = sorted(helpers & loose & asked)
    if lost:
        raise NoTest(f"the rule uses {', '.join(lost)}, a loop variable or parameter of the spec, inside a lambda or an expression")
    parts = []
    for n in keep:
        if n.lineno == 0:
            parts.append(f"from {n.module} import {n.names[0].name}")
            continue
        first = min([n.lineno] + [d.lineno for d in getattr(n, "decorator_list", [])])
        lines = src.splitlines()[(n.lineno if getattr(n, "name", "") == p.bound else first) - 1:n.end_lineno]
        parts.append("\n".join(lines))
    text_ = "\n".join(parts) + "\n" + code
    used = {a for al in alias if al in done for a in re.findall(rf"\b{re.escape(al)}\.(\w+)", text_)} | {h for h in helpers if h in globals()} \
        | {h for h, n in named.items() if n in uses}
    need, order = set(used) & (set(MINI) | {"same", "plain", "run"}), []
    if used & {"ints", "floats", "text", "lists", "pick", "one_of", "prop"}:
        raise NoTest("the property uses a generator inside its body")
    if "command" in need or "plain" in need:
        need |= {"wire", "unwire"}
    for h in ("wire", "unwire", "plain", "same", "run", "command", "assume", "tag"):
        if h in need:
            t = RUN_MINI if h == "run" else MINI.get(h) or inspect.getsource(globals()[h])
            order.append(re.sub(rf"\b{h}\(", f"{named.get(h, h)}(", t))
    spaces = {al: {h: named.get(h, h) for h in used & need} for al in alias & done}
    whole = "\n".join(order) + text_
    have = {a for a in top if top[a] in keep}
    imports = [f"import {full}" for m, full in sorted(MODS.items()) if m not in have and re.search(rf"\b{m}\.", whole)]
    if re.search(r"\bdt\.", whole) and "dt" not in have:
        imports.append("import datetime as dt")
    if any(spaces.values()):
        imports.append("import types")
    slug = re.sub(r"\W+", "_", p.name, flags=re.ASCII).strip("_").lower() or "case"
    first = [t for n, t in zip(keep, parts) if isinstance(n, (ast.Import, ast.ImportFrom, ast.Expr))]
    rest = [(n.lineno, isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)), t) for n, t in zip(keep, parts) if t not in first]
    return {"imports": imports, "first": first, "helpers": order, "spaces": spaces, "rest": rest, "name": f"test_{slug}", "body": setup + body}


def join_tests(tests):
    """One file for all tests, with the shared parts once. Returns (code, test names)."""
    once = lambda key: list(dict.fromkeys(x if isinstance(x, str) else tuple(x) for t in tests for x in t[key]))
    out, names = "\n".join(sorted(once("imports")) + once("first")) + "\n", []
    for h in once("helpers"):
        out += "\n\n" + h
    spaces = collections.defaultdict(dict)
    for t in tests:
        for al, d in t["spaces"].items():
            spaces[al].update(d)
    for al, d in sorted(spaces.items()):
        if d:
            out += f"\n\n{al} = types.SimpleNamespace({', '.join(f'{h}={n}' for h, n in sorted(d.items()))})\n"
    last = True
    for _, block, text_ in sorted(once("rest")):
        out += ("\n\n" if block or last else "") + text_ + "\n"
        last = block
    for t in tests:
        name, n = t["name"], 2
        while name in names:
            name, n = f"{t['name']}_{n}", n + 1
        names.append(name)
        out += f"\n\ndef {name}():\n" + "\n".join("    " + c for c in t["body"]) + "\n"
    return out.lstrip("\n"), names


# ---------------------------------------------------------------- worker: runs one case at a time

def classify(p, e, root, spec):
    frames = traceback.extract_tb(e.__traceback__)
    me = os.path.realpath(__file__)
    paths = [os.path.realpath(f.filename) for f in frames]
    if isinstance(e, Wrong):
        return {"kind": "wrong", "key": ["wrong", p.name, e.label], "type": "wrong answer", "msg": e.label, "detail": e.detail, "raised": e.raised}
    in_spec = paths[-1] == spec
    if isinstance(e, AssertionError) and in_spec:
        line = frames[-1].line or ""
        return {"kind": "wrong", "key": ["wrong", p.name, frames[-1].lineno], "type": "wrong answer", "msg": str(e)[:300] or line, "detail": line if str(e) else ""}
    name = type(e).__name__
    own = [i for i, f in enumerate(paths) if f.startswith(root + os.sep) and f != spec and not any(x in f.split(os.sep) for x in {"node_modules", "site-packages"})]
    other = [i for i, f in enumerate(paths) if f not in (me, spec) and os.path.exists(f)]
    place = ""
    if own or other:
        i = (own[0] if isinstance(e, RecursionError) else own[-1]) if own else other[-1]
        shown = os.path.relpath(paths[i], root) if own else os.path.basename(paths[i])
        place = f"{shown} in {frames[i].name}" if isinstance(e, RecursionError) else f"{shown}:{frames[i].lineno} in {frames[i].name}"
    place = getattr(e, "at", "") or place
    return {"kind": "crash", "key": ["crash", name, place or [p.name, re.sub(r"\d+|'.*'|\".*\"", "", str(e))[:60]]], "type": name, "msg": str(e)[:300], "place": place,
            "in_spec": in_spec and not STATE.remote and not own}


def run_case(p, src, root, spec):
    STATE.tags, STATE.remote, STATE.wrapped = [], False, []
    r = {}
    try:
        STATE.phase("G")
        try:
            values = [g.draw(src) for g in p.gens]
        except (Discard, Stop):
            raise
        except Exception as e:
            at = traceback.extract_tb(e.__traceback__)[-1]
            raise Stop(f"a generator raised {type(e).__name__}: {e} ({os.path.basename(at.filename)}:{at.lineno})")
        STATE.phase("P")
        ok, out = p.body(*values)
        r = {"r": "ok", "refused": None if ok else out,
             "out": hashlib.md5(re.sub(r" at 0x[0-9a-f]+", "", _repr(out)[:20000]).encode("utf-8", "replace")).hexdigest()[:12], "none": out is None}
    except Discard:
        r = {"r": "discard"}
    except Refused as e:
        r = {"r": "refused", "refused": str(e)}
    except Stop as e:
        r = {"r": "stop", "msg": str(e)}
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        r = {"r": "fail", "fail": classify(p, e, root, spec), "choices": src.rec}
    r.update(tags=STATE.tags, thrown=src.thrown, inp=hashlib.md5(repr(src.rec).encode()).hexdigest()[:12])
    return r


def worker(spec, root):
    link, back = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(2, 1)

    def send(d):
        back.write(json.dumps(d).encode() + b"\n")
        back.flush()

    def phase(p):
        back.write(p.encode() + b"\n")
        back.flush()
    sys.modules["breakit"] = sys.modules["__main__"]
    sys.path[0] = os.path.dirname(spec)
    mod = types.ModuleType("nobluff_spec")
    mod.__file__ = spec
    sys.modules["nobluff_spec"] = mod
    try:
        with open(spec, encoding="utf-8") as f:
            exec(compile(f.read(), spec, "exec"), mod.__dict__)
    except Stop as e:
        return send({"stop": str(e)})
    except BaseException as e:
        at = [f for f in traceback.extract_tb(e.__traceback__) if os.path.realpath(f.filename) == spec]
        where = f" (spec line {at[-1].lineno})" if at else f" (spec line {e.lineno})" if isinstance(e, SyntaxError) else ""
        return send({"stop": f"the spec did not load: {type(e).__name__}: {e}{where}"})
    if not STATE.commands and sys.platform.startswith("linux"):
        try:
            import resource
            with open("/proc/self/statm") as f:
                used = int(f.read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
            hard = resource.getrlimit(resource.RLIMIT_AS)[1]
            resource.setrlimit(resource.RLIMIT_AS, (used + 2 * 1024 ** 3 if hard < 0 else min(hard, used + 2 * 1024 ** 3), hard))
        except (ImportError, OSError, ValueError):
            pass
    STATE.phase = phase
    told = []
    for p in STATE.props:
        code_ = [f for r, f in p.roles.items() if r != "slow"]
        asserts, p.targets = explore(code_, spec, root)
        named = [f.__name__ for f in code_ if getattr(f, "__name__", "<") != "<lambda>" and (p.kind != "prop")]
        told.append({"name": p.name, "kind": p.kind, "counts": p.counts_refusals, "asserts": p.kind != "prop" or asserts, "targets": len(p.targets),
                     "funcs": sorted(set(named + [n for spots, _ in p.targets for _, n in spots]))})
    send({"props": told})
    by = {p.name: p for p in STATE.props}
    for line in link:
        q = json.loads(line)
        p = by[q["p"]]
        fresh = lambda: Source(choices=q["choices"]) if "choices" in q else Source(random.Random(f"{q['seed']}/{p.name}/{q['i']}"), q["size"])
        if q["op"] == "case":
            put_back = []
            STATE.spoil = q.get("spoil")
            if STATE.spoil:
                if q["i"] == 0:
                    STATE.first, STATE.calls = {}, 0
                STATE.target = p.roles.get("back", p.roles["fn"])
                if p.kind == "prop":
                    spots, real = p.targets[q["target"]]
                    for holder, n in spots:
                        put = (lambda v, h=holder, n=n: h.__setitem__(n, v)) if isinstance(holder, dict) else (lambda v, h=holder, n=n: setattr(h, n, v))
                        put(spoiled(real))
                        put_back.append((put, real))
            r = run_case(p, fresh(), root, spec)
            STATE.spoil = None
            for put, real in put_back:
                put(real)
            send(r)
            continue
        src = fresh()
        phase("G")
        try:
            values = [g.draw(src) for g in p.gens]
        except (Discard, Stop):
            send({"r": "discard", "choices": src.rec})
            continue
        out = {"choices": src.rec, "shown": ", ".join(literal(v)[0] for v in values)}
        if STATE.commands:
            try:
                out["wire"] = json.dumps(wire(values))
            except (TypeError, ValueError):
                pass
        if q["op"] == "test":
            try:
                out["test"] = make_test(p, values, q["fail"], spec, q["seconds"], *q["flags"])
            except NoTest as e:
                out["why"] = str(e)
            except Exception as e:
                traceback.print_exc()
                out["why"] = f"this script could not turn the rule into code ({type(e).__name__}: {e})"
        out["flags"] = [STATE.remote, [r for r, f in p.roles.items() if id(f) in STATE.wrapped]]
        send(out)


# ---------------------------------------------------------------- controller

class Fatal(Exception):
    pass


class Runner:
    def __init__(self, safe, python, spec, root, timeout, tmp, env):
        # The worker starts again after every hang or crash, so compile this file only once.
        me, ready = os.path.realpath(__file__), os.path.join(tmp, "breakit.pyc")
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run([python, "-c", "import sys, py_compile; py_compile.compile(sys.argv[1], sys.argv[2], doraise=True)", me, ready],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        self.python, self.cmd = python, [python, ready if os.path.isfile(ready) else me, "--worker", spec, root]
        self.safe, self.root, self.timeout, self.p, self.buf, self.heard = safe, root, timeout, None, b"", []
        self.err = open(os.path.join(tmp, "stderr"), "w+b")
        self.env = {**env, "PYTHONHASHSEED": "0"}

    def kill(self):
        if self.p:
            self.heard.append(self.tail())
            self.safe.stop(self.p)
            self.p.stdin.close()
            self.p.stdout.close()
        self.p, self.buf = None, b""

    def tail(self):
        self.err.seek(0, 2)
        self.err.seek(max(0, self.err.tell() - 1200))
        return self.err.read().decode("utf-8", "replace").strip()

    def start(self):
        try:
            self.p = self.safe.start(self.cmd, self.root, self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err)
        except OSError as e:
            raise Fatal(f"cannot start Python: {e}")
        d = self.read(60, "S")
        if d.get("r") in ("hang", "died"):
            raise Fatal(f"the spec {'took over 60 seconds to load' if d['r'] == 'hang' else 'ended Python while loading'}\n{self.tail()}")
        if "stop" in d:
            raise Fatal(d["stop"] + python_hint(d["stop"], self.cmd[0]))
        self.props = d["props"]

    def read(self, timeout, phase="P"):
        limit = time.monotonic() + timeout
        fd = self.p.stdout.fileno()
        while True:
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if len(line) > 1:
                    return json.loads(line)
                phase = line.decode()
                limit = time.monotonic() + (30 if phase == "S" else timeout)
            left = limit - time.monotonic()
            ready = select.select([fd], [], [], max(0, left))[0]
            chunk = os.read(fd, 1 << 20) if ready else None
            if chunk:
                self.buf += chunk
                continue
            code = None
            if chunk == b"":
                try:
                    code = self.p.wait(1)
                except subprocess.TimeoutExpired:
                    pass
            self.kill()
            return {"r": "hang" if chunk is None else "died", "phase": phase, "code": code}

    def ask(self, q, timeout=None):
        if self.p is None:
            self.start()
        try:
            self.p.stdin.write(json.dumps(q).encode() + b"\n")
            self.p.stdin.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.kill()
            return self.ask(q, timeout)
        d = self.read(timeout or self.timeout)
        if q["op"] != "case" or d["r"] not in ("hang", "died"):
            return d
        who = {"G": "a generator in the spec", "M": "the simple version in the spec", "S": "the command, while starting,"}.get(d["phase"])
        if who:
            extra = " It must answer the ping line and flush after every line." if d["phase"] == "S" else ""
            return {"r": "stop", "msg": f"{who} {'did not finish in time' if d['r'] == 'hang' else 'ended the process'}.{extra}\n{self.tail() if d['phase'] == 'S' else ''}".strip()}
        if d["r"] == "hang":
            f = {"kind": "hang", "key": ["hang", q["p"]], "type": "hang", "msg": f"no answer after {timeout or self.timeout:g}s"}
        else:
            code = d["code"]
            try:
                how = signal.Signals(-code).name if code is not None and code < 0 else f"exit code {code}"
            except ValueError:
                how = f"signal {-code}"
            f = {"kind": "crash", "key": ["died", q["p"], how], "type": "ProcessDied", "msg": f"the whole process ended ({how})"}
        return {"r": "fail", "fail": f, "choices": None}


def weight(c):
    """Order for one choice: smaller is simpler."""
    if isinstance(c, float):
        if math.isnan(c):
            return (1, 4)
        if math.isinf(c):
            return (1, 2 + (c < 0))
        return (1, 0, not c.is_integer(), len(repr(abs(c))) if not c.is_integer() else 0, abs(c), math.copysign(1, c) < 0)
    return (0, c)


def simpler(a, b):
    return len(a) < len(b) if len(a) != len(b) else [weight(c) for c in a] < [weight(c) for c in b]


def rounds(bits):
    return sorted({b ** k + d for b, top in ((2, bits + 2), (10, bits * 30103 // 100000 + 2)) for k in range(1, top) for d in (-1, 0, 1)})


def shrink(best, test, seconds):
    """test(choices) gives the tidied choices if they fail in the same way, else None."""
    stop_at, seen, history = time.monotonic() + seconds, set(), [best]

    def attempt(cand):
        nonlocal best
        k = repr(cand)
        if k in seen or time.monotonic() > stop_at:
            return False
        seen.add(k)
        if len(seen) > 5000:
            raise TimeoutError
        got = test(cand)
        if got is None or not simpler(got, best):
            return False
        best = got
        history.append(best)
        return True

    def digits():
        """Numbers written in text: 100000 becomes 90000 when that still fails. Taking out one digit alone would not."""
        nought = _RANK["0"]
        for i in range(1, len(best)):
            c = best[i]
            if best[i - 1] == 1 and type(c) is int and 127 < c < 0x110000 and unicodedata.digit(chr(c), None) is not None:
                attempt(best[:i] + [nought + unicodedata.digit(chr(c))] + best[i + 1:])
        is_digit = lambda k: k + 1 < len(best) and best[k] == 1 and type(best[k + 1]) is int and nought <= best[k + 1] <= nought + 9
        i = 0
        while i < len(best) and time.monotonic() < stop_at:
            n = 0
            while is_digit(i + 2 * n):
                n += 1
            if n > 1:
                put_ = lambda text_: best[:i] + [x for d in text_ for x in (1, nought + int(d))] + best[i + 2 * n:]
                if attempt(put_("9" * (n - 1))):
                    n -= 1
                    any(attempt(put_(str(d) + "0" * (n - 1))) for d in range(1, 9))
                    any(attempt(put_("9" * k + "0" * (n - k))) for k in range(1, n))
                    continue
            i += 2 * n or 1

    def lower(places):
        """Reduce the equal numbers at these places together."""
        at = lambda v: [v if i in places else c for i, c in enumerate(best)]
        c = best[min(places)]
        for v in (0, 1, 2, c - 1):
            if 0 <= v < c and (v < 3 or c < 2 ** 71 or c % 2 == 0) and attempt(at(v)):
                c = v
                break
        lo = c % 2
        if c > 2 ** 71:  # try round numbers first, then search exactly only if the gap is small
            code = lambda v: 2 * v - lo
            vals = rounds(max(c.bit_length(), 64))
            at_most = bisect.bisect_left(vals, (c + lo) // 2)
            known, a, z, n = vals[at_most] == (c + lo) // 2, -1, at_most, len(best)
            while z - a > 1 and time.monotonic() < stop_at:
                m = (a + z) // 2
                if attempt(at(code(vals[m]))):
                    if len(best) != n:
                        return
                    z = m
                else:
                    a = m
            if z < at_most or known:
                c, lo = code(vals[z]), code(vals[a]) if a >= 0 else lo
                if c - lo > 2 ** 71:
                    return
        elif c > 3:
            v = lo + 4
            while v < c:  # climb from small values first: cheap when only big ones fail
                n = len(best)
                if attempt(at(v)):
                    if len(best) != n:
                        return
                    c = v
                    break
                lo, v = v, v * 8 + lo % 2
        while c - lo > 2 and time.monotonic() < stop_at:
            m = (lo + c) // 2
            m -= (m - c) % 2
            if m <= lo:
                break
            n = len(best)
            if attempt(at(m)):
                if len(best) != n:
                    return
                c = m
            else:
                lo = m

    try:
        while time.monotonic() < stop_at:
            before = best
            size = len(best) // 2
            sizes = []
            while size > 16:
                sizes.append(size)
                size //= 2
            for size in sizes + list(range(min(16, len(best)), 0, -1)):
                i = len(best) - size
                while i >= 0 and time.monotonic() < stop_at:
                    if not attempt(best[:i] + best[i + size:]):
                        i -= 1 if size <= 16 and len(best) < 400 else size
                    else:
                        i = min(i, len(best) - size)
            values = collections.defaultdict(set)
            for i, c in enumerate(best):
                if not isinstance(c, float) and c > 1:
                    values[c].add(i)
            for c in sorted(values, reverse=True):
                if len(values[c]) > 1 and all(i < len(best) and best[i] == c for i in values[c]):
                    lower(values[c])
            i = 0
            while i < len(best) and time.monotonic() < stop_at:
                c = best[i]
                if isinstance(c, float):
                    for _ in range(60):
                        c = best[i] if i < len(best) and isinstance(best[i], float) else 0.0
                        fin = math.isfinite(c)
                        cands = [0.0, 1.0, 2.0, 10.0, 0.5, abs(c)] + ([float(math.trunc(c)), round(c, 1), round(c, 2), round(c, 4)] +
                                 [float(math.trunc(c / d)) for d in (1e100, 1e10, 1000, 10, 2)] + [c - math.copysign(1, c)] if fin else [1e308, math.inf])
                        if not any(weight(v) < weight(c) and attempt(best[:i] + [v] + best[i + 1:]) for v in cands):
                            break
                elif c:
                    lower({i})
                i += 1
            digits()
            for i in range(len(best) - 1):
                if i + 1 < len(best) and weight(best[i + 1]) < weight(best[i]):
                    attempt(best[:i] + [best[i + 1], best[i]] + best[i + 2:])
            if best == before:
                break
    except TimeoutError:
        pass
    return history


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


def snapshot(safe, spec, tmp):
    root = Path(tmp) / "copy"
    files = safe.survey()
    safe.check_size([(files, 1)])
    safe.copy(root, files)
    if not safe.under(str(spec), safe.root):
        shutil.copy(str(spec), str(tmp))
        return str(Path(tmp) / spec.name), str(root)
    return str(bring(safe, root, spec)), str(root)


def confirm_test(run_, code, name, fail, tmp):
    """Run the written test and see that it fails for the same reason."""
    f = Path(tmp) / "test_regression.py"
    f.write_text(code + f"\n\ntry:\n    {name}()\nexcept BaseException as e:\n    print('RAISED', type(e).__name__, flush=True)\nelse:\n    print('PASSED', flush=True)\n",
                 encoding="utf-8")
    code_, out, _ = run_.safe.run([run_.cmd[0], str(f)], run_.root, run_.env, run_.timeout * 2 + (35 if "def command(" in code else 10), merge=False)
    if code_ is None:
        return False
    raised = re.findall(r"^RAISED (.*)$", out, re.M)
    if fail["kind"] == "hang":
        return raised[-1:] in (["TimeoutError"], ["TimeoutExpired"])
    if fail["type"] == "ProcessDied" and not raised:
        return "PASSED" not in out
    return bool(raised) and raised[-1] in ({fail["type"]} if fail["kind"] == "crash" else {"AssertionError", fail.get("raised")})


def token(name, choices):
    return base64.urlsafe_b64encode(zlib.compress(json.dumps([name, choices]).encode(), 9)).decode()


def cut(s, n=600):
    return s if len(s) <= n else f"{s[:n]}... ({len(s)} characters)"


def investigate(g, run_, a, tmp):
    """Repeat, shrink and repeat again. Fills in g."""
    fail, name = g["fail"], g["prop"]
    hang = fail["kind"] == "hang"

    def once(choices, timeout=None):
        r = run_.ask({"op": "case", "p": name, "choices": choices}, timeout)
        return r if r["r"] == "fail" and r["fail"]["key"] == fail["key"] else None

    def steady(choices):
        run_.kill()
        n = 1 if hang else 3
        return sum(bool(once(choices, a.timeout * 2 if hang else None)) for _ in range(n)), n

    start = None
    for ex in sorted(g["examples"], key=len):
        hits, n = steady(ex)
        if hits == n:
            start = ex
            break
        g["hits"] = max(g.get("hits", 0), hits)
    if start is None:
        g["unstable"], g["best"] = True, min(g["examples"], key=len)
        g["shown"] = run_.ask({"op": "show", "p": name, "choices": g["best"]}).get("shown", "")
        return
    quick = min(a.timeout, max(.4, g["slowest"] * 20)) if hang else None

    def test(c):
        r = once(c, quick)
        if not r:
            return None
        return r["choices"] if r["choices"] is not None else run_.ask({"op": "show", "p": name, "choices": c})["choices"]
    history = shrink(start, test, a.shrink_seconds * (2 if hang else 1))
    lo, hi = 0, len(history) - 1
    if hi and steady(history[hi])[0] < (1 if hang else 3):
        while hi - lo > 1:
            m = (lo + hi) // 2
            lo, hi = (m, hi) if steady(history[m])[0] == (1 if hang else 3) else (lo, m)
        hi = lo
    g["best"] = history[hi]
    last = once(g["best"], a.timeout * 2 if hang else None)
    if last:
        g["fail"] = fail = last["fail"]
    r = run_.ask({"op": "show", "p": name, "choices": g["best"]})
    g["shown"], g["wire"] = r.get("shown", ""), r.get("wire")
    if hang:
        run_.kill()
        r["flags"] = [g["remote"], []]
    r = run_.ask({"op": "test", "p": name, "choices": g["best"], "fail": fail, "seconds": a.timeout, "flags": r.get("flags", [False, []])})
    if r.get("test"):
        code, names = join_tests([r["test"]])
        if confirm_test(run_, code, names[0], fail, tmp):
            g["test"] = r["test"]
        else:
            g["why"] = "one was written, but it did not fail in the same way when run alone. The rule may depend on state set up in the spec"
    else:
        g["why"] = r.get("why") or "the process ended while writing it"


def check(p, run_, a, seed, budget, groups):
    s = collections.Counter()
    inputs, outputs, tags, refused = set(), set(), collections.Counter(), collections.Counter()
    began, slowest, why, none, spec_only, sample = time.monotonic(), 0, "", 0, 0, ""
    i = 0
    while s["counted"] < a.cases:
        if s["thrown"] > 10 * a.cases:
            why = "too many inputs were thrown away. Generate valid inputs directly instead of filtering"
            break
        if time.monotonic() - began > budget:
            why = f"ran out of time after {s['counted']} of {a.cases} cases. Raise --max-seconds or lower --cases"
            break
        if s["hangs"] >= 3 or s["deaths"] >= 20:
            break
        q = {"op": "case", "p": p["name"], "seed": seed, "i": i, "size": min(1, .05 + 3 * i / a.cases)}
        i += 1
        t = time.monotonic()
        r = run_.ask(q)
        took = time.monotonic() - t
        s["thrown"] += r.get("thrown", 0)
        if r["r"] == "stop":
            why = r["msg"]
            break
        if r["r"] in ("discard", "refused"):
            s["thrown"] += 1
            if r["r"] == "refused":
                refused[r["refused"]] += 1
            continue
        s["counted"] += 1
        inputs.add(r.get("inp", i))
        tags.update(set(r.get("tags", [])))
        if r["r"] == "ok":
            slowest = max(slowest, took)
            s["ok"] += 1
            outputs.add(r["out"])
            none += r["none"]
            if r["refused"]:
                refused[r["refused"]] += 1
            continue
        f = r["fail"]
        choices = r["choices"]
        if choices is None:
            choices = run_.ask({**q, "op": "show"}).get("choices", [])
            s["deaths"] += f["kind"] != "hang"
        k = json.dumps(f["key"])
        if f["kind"] == "hang":
            if k not in groups:
                run_.kill()
                again = run_.ask({"op": "case", "p": p["name"], "choices": choices}, a.timeout * 2)
                if again["r"] != "fail":
                    s["slow"] += 1
                    if s["slow"] >= 5:
                        why = f"many cases took longer than --timeout {a.timeout:g} but did finish. Raise --timeout"
                        break
                    continue
            s["hangs"] += 1
        s["bad"] += 1
        if f.get("in_spec"):
            spec_only += 1
            sample = f"{f['type']}: {f['msg']}"
        g = groups.setdefault(k, {"fail": f, "prop": p["name"], "examples": [], "n": 0, "props": collections.Counter(), "remote": False, "slowest": 0})
        g["n"] += 1
        g["props"][p["name"]] += 1
        if g["prop"] == p["name"]:
            g["slowest"] = slowest
            g["examples"] = sorted(g["examples"] + [choices], key=len)[:3]
    if spec_only and spec_only == s["counted"]:
        why = f"every case raised inside the spec itself ({sample}). Fix the spec first"
        for k in [k for k, g in groups.items() if g["prop"] == p["name"] and g["fail"].get("in_spec")]:
            del groups[k]
        s["bad"] = 0
    elif not why and not s["bad"] and p["counts"] and p["kind"] != "rejects" and sum(refused.values()) >= s["counted"]:
        why = "every input was refused, so nothing past the first check was tested. Generate inputs the code accepts"
    elif not why and not s["bad"] and p["kind"] == "prop" and not p["targets"] and not p["asserts"]:
        why = "it calls no project function and has no assert, so nothing was checked"
    mark = "FAIL" if s["bad"] else "?" if why else "ok"
    print(f"{mark:5}{p['name']}: {s['counted']} counted, {s['thrown']} thrown away, {len(inputs)} different inputs, "
          + ("results not recorded (return them from the property)" if none and none == s["ok"] and p["kind"] == "prop" else f"{len(outputs)} different results"))
    if refused:
        print("     refused with a listed error: " + ", ".join(f"{k} {n}" for k, n in refused.most_common(6)))
    if tags:
        print("     tags: " + ", ".join(f"{k} {n / s['counted']:.0%}" for k, n in tags.most_common(20)))
    if why:
        print(f"     could not finish: {why}")
    if s["slow"]:
        print(f"     {s['slow']} cases were slow but finished on a second try")
    if not p["asserts"] and not s["bad"]:
        print("     note: it has no assert, so it only looks for crashes and hangs")
    if s["ok"] >= 20 and not s["bad"] and not why:
        if p["kind"] not in ("rejects", "prop") and len(outputs) == 1:
            print("     weak: every case gave the same result")
        elif p["counts"] and p["kind"] != "rejects" and sum(refused.values()) > .8 * s["counted"]:
            print("     weak: most inputs were refused. Add b.near([...valid examples...])")
    if s["bad"] == s["counted"] > 5:
        print("     every case failed, so check the property before blaming the code")
    return "bad" if s["bad"] else "unsure" if why else "ok"


def report(k, g):
    f = g["fail"]
    head = {"crash": "CRASH", "hang": "HANG", "wrong": "WRONG ANSWER"}[f["kind"]]
    say = lambda label, v: print(f"   {label}{cut(' '.join(v.split()), 200)}")
    what = cut(" ".join((f"{f['type']}: {f['msg']}" if f["kind"] == "crash" else f["msg"]).split()), 200)
    print(f"\n{k}. {head}: {what}" + (f", at {f['place']}" if f.get("place") else ""))
    if "best" in g:
        say("one input: " if g.get("unstable") else "smallest input found: ", g["shown"])
        if g.get("wire"):
            say("as JSON: ", g["wire"])
        for line in f.get("detail", "").splitlines():
            say("", line)
    if f["type"] == "ModuleNotFoundError":
        print("   check this:" + python_hint(f"{f['type']}: {f['msg']}", "this Python").replace("\n", " "))
    print(f"   broke: {', '.join(f'{n} ({c} cases)' for n, c in g['props'].items())}")
    if "best" not in g:
        print("   not shrunk: too many kinds of failure. Fix the ones above first")
    elif g.get("unstable"):
        print("   CHECK THIS: it did not fail every time when run alone. Look for shared state, time or randomness, in the code or the spec")
    else:
        if f.get("in_spec"):
            print("   check this: the error came from a line in the spec, so the spec may be at fault")
        if not g.get("test"):
            print(f"   no test could be written: {g['why']}. Write it by hand from the input above")
        t = token(g["prop"], g["best"])
        if len(t) < 300 or not g.get("test"):
            print(f"   replay: {t}")


def related(ranked):
    """Failures that probably share a cause: same function, and overlapping smallest inputs or a crash in the same place."""
    marks = lambda g: set(re.findall(r"'(?:[^'\\]|\\.)+'|\d+(?:\.\d+)?", g["shown"])) - {"0", "1"}
    crashed = lambda g: g["fail"].get("place", "").rpartition(" in ")[2]
    sets = []
    for k, g in enumerate(ranked, 1):
        if "best" not in g or g.get("unstable"):
            continue
        for other in sets:
            hits = [h for _, h in other if set(h["funcs"]) & set(g["funcs"])
                    and (h["shown"] == g["shown"] or marks(h) & marks(g) or crashed(g) and crashed(g) == crashed(h))]
            if hits:
                other.append((k, g))
                break
        else:
            sets.append([(k, g)])
    for group in sets:
        if len(group) > 1:
            funcs = sorted(set.intersection(*[set(g["funcs"]) for _, g in group])) or sorted(set(group[0][1]["funcs"]))
            yield f"{', '.join(str(k) for k, _ in group[:-1])} and {group[-1][0]} may share a cause ({', '.join(funcs)}). Fix one, then run again."


def print_tests(ranked, run_, tmp):
    have = [g for g in ranked if g.get("test")]
    if not have:
        return
    code, names = join_tests([g["test"] for g in have])
    apart = [] if len(have) == 1 else [g for g, n in zip(have, names) if not confirm_test(run_, code, n, g["fail"], tmp)]
    files = [[g["test"] for g in have if g not in apart]] + [[g["test"]] for g in apart]
    print("\nRegression tests, each run once and seen to fail:")
    for tests in filter(None, files):
        print("\n```python\n" + join_tests(tests)[0] + "```")


SPOILS = {"none": "empty answers", "nudge": "slightly wrong answers", "stuck": "the same answer every time", "flips": "answers that change between calls",
          "raises": "an unexpected error", "accepts": "invalid input let through", "input": "a changed input"}


def can_fail(p, run_, a, seed):
    """Damage the answers of the code under test and see whether the property notices."""
    def fails(**extra):
        counted = 0
        for i in range(10 * min(200, a.cases)):
            r = run_.ask({"op": "case", "p": p["name"], "seed": seed, "i": i, "size": min(1, .05 + i / 100), **extra})
            if r["r"] == "stop" and not extra:
                return r["msg"]
            if r["r"] == "fail":
                return True
            counted += r["r"] == "ok"
            if counted >= min(200, a.cases):
                break
        return False if counted or extra else "every input was thrown away or refused"
    real = fails()
    if real is True:
        print(f"yes  {p['name']}: already fails on the real code")
        return "yes"
    if real or (p["kind"] == "prop" and not p["targets"]):
        print(f"?    {p['name']}: {real or 'no project function found in it. Break the code by hand to test this one'}")
        return "?"
    modes = {"never_crashes": ["raises"], "rejects": ["accepts"], "keeps_input": ["input"]}.get(p["kind"], ["none", "nudge", "stuck", "flips"])
    if not p["asserts"]:
        modes = ["raises"]
    saw = [m for m in modes if any(fails(spoil=m, target=t) is True for t in range(p["targets"] if p["kind"] == "prop" else 1))]
    missed = [SPOILS[m] for m in modes if m not in saw]
    print(f"{'yes' if saw else 'NO':5}{p['name']}: " + "; ".join(filter(None, [saw and "notices " + ", ".join(SPOILS[m] for m in saw), missed and "misses " + ", ".join(missed)])))
    return "yes" if saw else "NO"


def promises(files):
    """Print signatures and docstrings without the code. Reads the files, runs nothing."""
    def signature(node, lines):
        out, depth, last = "", 0, None
        feed = iter(lines[node.lineno - 1:node.end_lineno])
        for t in tokenize.generate_tokens(lambda: next(feed, "")):
            if t.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                continue
            if t.string == ":" and not depth:
                return out
            depth += (t.string in "([{") - (t.string in ")]}") if t.string else 0
            out += (" " if last and out[-1] not in "([{" and t.string not in ")]}" and last != t.start else "") + t.string
            last = t.end
        return out

    def show(body, lines, pad):
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and (not n.name.startswith("_") or n.name == "__init__"):
                print(f"\n{pad}{signature(n, lines)}")
                for line in (ast.get_docstring(n) or "(no docstring)").splitlines():
                    print(f"{pad}    {line}".rstrip())
                if isinstance(n, ast.ClassDef):
                    show(n.body, lines, pad + "    ")
    for f in files:
        if not f.endswith(".py"):
            raise Fatal(f"--docs reads Python files only, not {f}. For other languages read the README and type definitions")
        try:
            with tokenize.open(f) as h:
                src = h.read()
            tree = ast.parse(src)
        except (OSError, SyntaxError, UnicodeDecodeError) as e:
            raise Fatal(f"cannot read {f}: {e}")
        print(f"== {f}")
        if ast.get_docstring(tree):
            print(ast.get_docstring(tree))
        show(tree.body, src.splitlines(True), "")
    print("\nsignatures and docstrings only, nothing was checked")
    return 2


def main():
    if sys.argv[1:2] == ["--worker"]:
        return worker(os.path.realpath(sys.argv[2]), os.path.realpath(sys.argv[3]))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec", nargs="?", help="Python file that states the properties")
    ap.add_argument("--cases", type=int, default=1000, help="cases that must count, per property (default 1000)")
    ap.add_argument("--seed", type=int, help="repeat an earlier run")
    ap.add_argument("--timeout", type=float, default=3, help="seconds before one case counts as a hang (default 3)")
    ap.add_argument("--max-seconds", type=float, default=300, help="time for all properties, not counting shrinking (default 300)")
    ap.add_argument("--shrink-seconds", type=float, default=10, help="time to shrink each failure (default 10)")
    ap.add_argument("--only", help="regex of property names to run")
    ap.add_argument("--sample", type=int, metavar="N", help="print N inputs per property and check nothing (always exit 2)")
    ap.add_argument("--docs", nargs="+", metavar="FILE", help="print signatures and docstrings of Python files, without the code (always exit 2)")
    ap.add_argument("--can-fail", action="store_true", help="damage the answers of your code on purpose and see which properties notice. Exit 1 if one never does")
    ap.add_argument("--replay", metavar="TOKEN", help="run one saved failure again")
    ap.add_argument("--python", metavar="PATH", help="Python that can import the project, such as .venv/bin/python. Default: the active virtual environment, else .venv, else this Python")
    ap.add_argument("--here", action="store_true", help="run in this folder, not a copy. The code may then change your files")
    Safety.options(ap)
    a = ap.parse_args()
    if a.docs:
        return promises(a.docs)
    if not a.spec:
        ap.error("give a spec file, or --docs")
    spec = Path(a.spec)
    if not spec.is_file():
        raise Fatal(f"no such spec: {spec}")
    if a.cases < 1 or a.timeout <= 0 or a.max_seconds <= 0:
        raise Fatal("--cases, --timeout and --max-seconds must be above zero")
    python = own_python(a.python, Path.cwd(), fatal)
    safe = Safety(".", a, fail=fatal)
    with safe.temp("breakit-") as tmp:
        return examine(safe, a, spec, python, str(tmp))


def fatal(message):
    raise Fatal(message)


def examine(safe, a, spec, python, tmp):
    run_ = None
    try:
        path, root = (str(spec.resolve()), safe.root) if a.here else snapshot(safe, spec.resolve(), tmp)
        run_ = Runner(safe, python, path, root, a.timeout, tmp, safe.env(root))
        run_.start()
        props = [p for p in run_.props if not a.only or re.search(a.only, p["name"])]
        if not props:
            raise Fatal("no properties to check" + (f" match {a.only!r}" if a.only else ". State at least one, such as b.never_crashes(...)"))
        if a.replay:
            try:
                name, choices = json.loads(zlib.decompress(base64.urlsafe_b64decode(a.replay)))
            except Exception:
                raise Fatal("that replay token is damaged")
            if name not in [p["name"] for p in run_.props]:
                raise Fatal(f"the spec no longer has a property called {name!r}")
            r = run_.ask({"op": "case", "p": name, "choices": choices})
            if r["r"] == "fail":
                f = r["fail"]
                print(f"still fails: {f['type']}: {f['msg']}" + (f"\n{f['detail']}" if f.get("detail") else ""))
                return 2 if spoiled_by(safe, json.dumps(f), run_.tail(), *run_.heard) else 1
            if r["r"] == "ok":
                print("this input now passes")
                return 0
            raise Fatal(r.get("msg") or "this input is no longer valid for the property, or was refused, so nothing was checked")
        seed = a.seed if a.seed is not None else random.SystemRandom().randrange(10 ** 6)
        if a.sample:
            for p in props:
                print(p["name"])
                for i in range(a.sample):
                    r = run_.ask({"op": "show", "p": p["name"], "seed": seed, "i": i, "size": min(1, .05 + i / a.sample)})
                    print("   " + (cut(r["shown"], 160) if "shown" in r else "(thrown away)"))
            print("\nsample only, nothing was checked")
            return 2
        print(f"seed {seed}\n", flush=True)
        if a.can_fail:
            c = collections.Counter(can_fail(p, run_, a, seed) for p in props)
            print(f"\n{c['yes']} can fail, {c['NO']} never did, {c['?']} unknown. This damages answers only; it says nothing about bugs in the real code.")
            return 2 if c["NO"] and spoiled_by(safe, run_.tail(), *run_.heard) else 1 if c["NO"] else 2 if c["?"] else 0
        groups, results, began = {}, [], time.monotonic()
        for n, p in enumerate(props):
            left = a.max_seconds - (time.monotonic() - began)
            results.append(check(p, run_, a, seed, max(0, left) / (len(props) - n), groups))
            sys.stdout.flush()
        ranked = sorted(groups.values(), key=lambda g: ({"crash": 0, "wrong": 1, "hang": 2}[g["fail"]["kind"]], -g["n"]))
        funcs = {p["name"]: p["funcs"] for p in run_.props}
        remote = "command(" in spec.read_text(encoding="utf-8")
        for k, g in enumerate(ranked, 1):
            g["remote"], g["funcs"] = remote, funcs[g["prop"]]
            if k <= 10:
                investigate(g, run_, a, tmp)
            report(k, g)
            sys.stdout.flush()
        hints = list(related(ranked))
        if hints:
            print("\n" + "\n".join(hints))
        print_tests(ranked, run_, tmp)
        c = collections.Counter(results)
        print(f"\n{len(props)} properties: {c['ok']} held, {c['bad']} broke, {c['unsure']} could not be checked. {len(groups)} separate failures.")
        if any("best" in g and not g.get("unstable") for g in groups.values()):
            print("Each failure repeated in a new process, unless marked CHECK THIS. After a fix: breakit.py " + a.spec + " --replay TOKEN")
        if c["ok"] and not groups:
            print("Held means no counterexample was found among these cases. It is not proof.")
        if groups and spoiled_by(safe, run_.tail(), *run_.heard, *(json.dumps(g["fail"], default=str) for g in groups.values())):
            return 2
        return 1 if groups else 2 if c["unsure"] else 0
    finally:
        if run_:
            run_.kill()
            run_.err.close()


def cli():
    try:
        return main()
    except Fatal as e:
        print(f"could not check: {e}", file=sys.stderr)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # a crash here must not look like a broken rule
        print(f"could not check: internal error, {type(e).__name__}: {e}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(cli())
