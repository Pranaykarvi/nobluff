#!/usr/bin/env python3
"""Compare the public interface of two versions of a project without importing or running it.

Reads Python, argparse and click flags, JSON OpenAPI specs, JSON Schema, package.json,
pyproject.toml, setup.cfg and .d.ts exports (approximate). Standard library only.

Levels: BREAKING (a call that worked can now fail), CHECK THIS (depends on how callers
use it, or can't be settled by reading), ADDED (safe for existing callers).
Python code that the project's packaging doesn't install is listed as INTERNAL and not counted.
Exit codes: 0 no breaking change found, 1 breaking change found, 2 could not check."""
import argparse
import ast
import builtins
import configparser
import difflib
import fnmatch
import json
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path, PurePosixPath

try:
    import tomllib
except ImportError:
    tomllib = None

NEVER = {".git", ".nobluff", "node_modules", "venv", ".venv", "env", "site-packages", "__pycache__", "vendor", "_vendor", "third_party", ".tox", "typeshed"}
BUILT = {"build", "dist"}
NOT_API = {"tests", "test", "__tests__", "docs", "doc", "examples", "example", "benchmarks", "migrations", "fixtures"}
CLI_ONLY = {"scripts", "tools", "bin", "script", "hack"}
NOT_API_FILE = re.compile(r"^(test_.*|.*_test|conftest|setup|noxfile|tasks|fabfile)\.pyi?$")
OTHER_CODE = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".swift", ".c", ".h", ".cc", ".cpp", ".hpp", ".scala", ".ex", ".pyx", ".proto", ".graphql"}
STDLIB = getattr(sys, "stdlib_module_names", None) or set(
    "abc argparse ast asyncio base64 builtins collections contextlib copy csv dataclasses datetime decimal enum functools hashlib importlib "
    "inspect io itertools json logging math operator os pathlib pickle random re shutil signal socket sqlite3 string struct subprocess sys "
    "tempfile textwrap threading time traceback types typing unittest urllib uuid warnings weakref xml zipfile __future__".split())
LEVELS = {"breaking": "BREAKING", "check": "CHECK THIS", "added": "ADDED"}


def fail(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


# ---------------------------------------------------------------- git

def git(*args, data=None, ok=False):
    try:
        r = subprocess.run(["git", *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env={**{k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_NAMESPACE")}, "GIT_OPTIONAL_LOCKS": "0"})
    except FileNotFoundError:
        fail("git is not installed")
    if r.returncode and not ok:
        fail(r.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
    return r


def commit(ref):
    if ref.startswith("-"):
        fail(f"not a git ref: {ref}")
    r = git("rev-parse", "--verify", "--quiet", ref + "^{commit}", ok=True)
    if r.returncode:
        fail(f"no such git ref: {ref}")
    return r.stdout.decode().strip()


def names_of(raw):
    return [os.fsdecode(x) for x in raw.split(b"\0") if x]


def wanted(path, roots):
    """Return 'api', 'cli' or None for a path. Ignored folder names don't count above a path the user named."""
    if roots:
        hit = [r for r in roots if path == r or r == "." or path.startswith(r + "/")]
        if not hit:
            return None
        root = max(hit, key=len)
        inner = PurePosixPath(PurePosixPath(path).name if path == root or root == "." and "/" not in path
                              else path if root == "." else path[len(root) + 1:])
        named = path == root
    else:
        inner, named = PurePosixPath(path), False
    dirs = set(inner.parts[:-1])
    if dirs & NEVER or (dirs & BUILT and not path.endswith(".d.ts")):
        return None
    if dirs & NOT_API or (NOT_API_FILE.match(inner.name) and not named):
        return None
    return "cli" if dirs & CLI_ONLY else "api"


def readable(path):
    n = path.rsplit("/", 1)[-1]
    return n.endswith((".py", ".pyi", ".json", ".d.ts")) or n in ("pyproject.toml", "setup.cfg", "setup.py")


def read_side(ref, roots, root, keep=None):
    """{path: bytes} of every file we know how to read, or of those that keep() picks."""
    out = {}
    keep = keep or (lambda p: readable(p) and (wanted(p, roots) or (p.rsplit("/", 1)[-1] == "setup.py" and wanted(p[:-8] + "x.py", roots))))
    if ref is None:
        for p in names_of(git("ls-files", "-co", "--exclude-standard", "-z").stdout):
            f = root / p
            if keep(p) and f.is_file() and not f.is_symlink():
                out[p] = f.read_bytes()
        return out
    items = []
    for row in git("ls-tree", "-r", "-z", ref).stdout.split(b"\0"):
        if row:
            meta, p = row.split(b"\t", 1)
            mode, kind, sha = meta.split()[:3]
            p = os.fsdecode(p)
            if kind == b"blob" and mode != b"120000" and keep(p):
                items.append((p, sha))
    raw, at = git("cat-file", "--batch", data=b"".join(s + b"\n" for _, s in items)).stdout, 0
    for p, _ in items:
        end = raw.index(b"\n", at)
        size = int(raw[at:end].split()[2])
        out[p] = raw[end + 1:end + 1 + size]
        at = end + size + 2
    return out


# ---------------------------------------------------------------- findings

class Report:
    def __init__(self):
        self.items, self.index, self.notes, self.unread = [], {}, [], []
        self.counts, self.part = {}, None

    def add(self, level, name, msg, old=None, new=None):
        key = (level, msg, old, new)
        if key in self.index:
            f = self.index[key]
            if name != f["name"] and name not in f["also"]:
                f["also"].append(name)
            return
        f = {"level": level, "name": name, "message": msg, "old": old, "new": new, "also": [], "part": self.part}
        self.index[key] = f
        self.items.append(f)

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)


# ---------------------------------------------------------------- Python model

class Bind:
    """One name in a module or class. kind: func, prop, class, const, iattr, import, module, external."""
    def __init__(self, kind, mod, node, name, **kw):
        self.kind, self.mod, self.node, self.name = kind, mod, node, name
        self.line = getattr(node, "lineno", 1)
        self.overloads, self.setter, self.in_init, self.owner, self.how = [], False, False, None, "instance"
        self.target = self.text = None
        self.__dict__.update(kw)

    @property
    def loc(self):
        return f"{self.mod.path}:{self.line}" if self.mod else None


class Mod:
    def __init__(self, name, path, tree, src, use):
        self.name, self.path, self.tree, self.src, self.use = name, path, tree, src, use
        self.is_pkg = path.rsplit("/", 1)[-1].startswith("__init__.")
        self.dir = path.rsplit("/", 1)[0] if "/" in path else ""
        self.binds, self.stars = {}, []
        self.all, self.all_ok, self.open = None, True, False
        self.me = Bind("module", self, None, name)

    def text(self, node, limit=60):
        try:
            s = ast.get_source_segment(self.src, node)
        except Exception:
            s = None
        s = re.sub(r"\s+", " ", s if s is not None else dump(node))
        return s if len(s) <= limit else s[:limit - 3] + "..."


def change(om, o, nm, n):
    """'old source to new source', showing the part that differs."""
    return clip(om.text(o, 10 ** 6), nm.text(n, 10 ** 6))


def dump(node):
    return re.sub(r", kind=(None|'u')", "", ast.dump(node)) if node is not None else None


def dotted(e):
    if isinstance(e, ast.Call):
        return dotted(e.func)
    if isinstance(e, ast.Subscript):
        return dotted(e.value)
    if isinstance(e, ast.Name):
        return e.id
    if isinstance(e, ast.Attribute):
        b = dotted(e.value)
        return f"{b}.{e.attr}" if b else e.attr
    return ""


def last(s):
    return s.rsplit(".", 1)[-1]


def clip(a, b, limit=60):
    """'a to b', cut around the first place where they differ, so that the difference shows."""
    if max(len(a), len(b)) <= limit:
        return f"{a} to {b}" + (" (written the same, defined differently)" if a == b else "")
    at = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    start = max(0, at - 20) if at > limit - 20 else 0
    cut = lambda s: "..." * bool(start) + (s[start:] if len(s) - start <= limit else s[start:start + limit - 3] + "...")
    return f"{cut(a)} to {cut(b)}" + (" (written the same, defined differently)" if a == b else "")


def brief(v):
    return ", ".join(map(repr, v[:5])) + (f" and {len(v) - 5} more" if len(v) > 5 else "")


def lost_gained(x, y):
    lost, more = [v for v in dict.fromkeys(x) if v not in y], [v for v in dict.fromkeys(y) if v not in x]
    return "; ".join(t for t in ("lost " + brief(lost) if lost else "", "gained " + brief(more) if more else "") if t)


def text_change(x, y):
    """What differs between two long strings."""
    a, b = x.split(), y.split()
    if a == b:
        return "only spaces or line breaks changed"
    if len(a) + len(b) > 6 and all(re.match(r"[\w$.:-]+,?$", w) for w in a + b):  # a list of words, not prose
        a, b = ([w.rstrip(",") for w in v] for v in (a, b))
        return lost_gained(a, b) or "order or duplicates changed"
    return "value changed from " + clip(repr(" ".join(a)), repr(" ".join(b)))


def literal(node):
    try:
        return True, ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False, None


def kwarg(call, name):
    return next((k.value for k in call.keywords if k.arg == name), None) if isinstance(call, ast.Call) else None


def is_main_guard(t):
    return isinstance(t, ast.Compare) and "__name__" in dump(t) and "__main__" in dump(t)


def is_typing_guard(t):
    return last(dotted(t)) == "TYPE_CHECKING"


def targets(t):
    if isinstance(t, ast.Name):
        yield t.id
    elif isinstance(t, (ast.Tuple, ast.List)):
        for e in t.elts:
            yield from targets(e)
    elif isinstance(t, ast.Starred):
        yield from targets(t.value)


FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def func_bind(node, mod, prev):
    decs = [dotted(d) for d in node.decorator_list]
    tails = [last(d) for d in decs]
    if any(d.endswith((".setter", ".deleter", ".getter")) for d in decs):
        if prev and prev.kind == "prop":
            prev.setter = prev.setter or "setter" in tails
            return prev
        return Bind("prop", mod, node, node.name, setter="setter" in tails)
    if any(t in ("property", "cached_property", "abstractproperty", "hybrid_property") or t.endswith("_property") for t in tails):
        return Bind("prop", mod, node, node.name, setter="cached_property" in tails)
    b = Bind("func", mod, node, node.name)
    b.how = "static" if "staticmethod" in tails else "class" if "classmethod" in tails or node.name in ("__new__", "__init_subclass__", "__class_getitem__") else "instance"
    if prev and prev.kind == "func" and prev.overloads and prev.is_overload:
        b.overloads = prev.overloads
    b.is_overload = "overload" in tails
    if b.is_overload:
        b.overloads = b.overloads + [node]
    return b


def namedtuple_class(node, name):
    """Rewrite X = namedtuple("X", "a b") as a class so its fields can be compared."""
    if last(dotted(node)) != "namedtuple" or not isinstance(node, ast.Call) or len(node.args) < 2:
        return None
    ok, f = literal(node.args[1])
    if not ok or not isinstance(f, (str, list, tuple)):
        return None
    f = f.replace(",", " ").split() if isinstance(f, str) else [str(x) for x in f]
    dflt = kwarg(node, "defaults")
    n = len(dflt.elts) if isinstance(dflt, (ast.Tuple, ast.List)) else len(f) if dflt is not None else 0
    if not f or not all(x.isidentifier() for x in f):
        return None
    body = "\n".join(f"  {x}: object" + (" = ..." if i >= len(f) - n else "") for i, x in enumerate(f))
    c = ast.parse(f"class {name}(NamedTuple):\n{body}").body[0]
    for x in ast.walk(c):
        if hasattr(x, "lineno"):
            x.lineno = node.lineno
    return c


def collect(body, mod, out, in_class=False, soft=False):
    """Fill out[name] with bindings. soft=True is an else/except branch, which must not override the main one."""
    def put(name, b):
        if not (soft and name in out):
            out[name] = b

    for s in body:
        if isinstance(s, FUNCS):
            put(s.name, func_bind(s, mod, out.get(s.name)))
        elif isinstance(s, ast.ClassDef):
            put(s.name, Bind("class", mod, s, s.name))
        elif isinstance(s, (ast.Assign, ast.AnnAssign)):
            for t in (s.targets if isinstance(s, ast.Assign) else [s.target]):
                for n in targets(t):
                    single = isinstance(t, ast.Name)
                    c = namedtuple_class(s.value, n) if single and s.value is not None else None
                    if c:
                        put(n, Bind("class", mod, c, n))
                    elif in_class and single and last(dotted(s.value)) == "property" and isinstance(s.value, ast.Call):
                        put(n, Bind("prop", mod, s, n, setter=len(s.value.args) > 1 or kwarg(s.value, "fset") is not None))
                    else:
                        put(n, Bind("const", mod, s, n, value=s.value if single else None, ann=getattr(s, "annotation", None)))
        elif isinstance(s, ast.Import) and not in_class:
            for a in s.names:
                n = a.asname or a.name.split(".")[0]
                put(n, Bind("import", mod, s, n, target=(0, a.name if a.asname else n, None), explicit=a.asname == a.name))
        elif isinstance(s, ast.ImportFrom) and not in_class:
            for a in s.names:
                if a.name == "*":
                    mod.stars.append((s.level, s.module or ""))
                else:
                    n = a.asname or a.name
                    put(n, Bind("import", mod, s, n, target=(s.level, s.module or "", a.name), explicit=a.asname == a.name))
        elif isinstance(s, ast.If):
            if is_main_guard(s.test):
                continue
            if is_typing_guard(s.test):
                if mod.open:
                    collect(s.body, mod, out, in_class, True)
            else:
                collect(s.body, mod, out, in_class, soft)
            collect(s.orelse, mod, out, in_class, not is_typing_guard(s.test) or soft)
        elif isinstance(s, ast.Try) or type(s).__name__ == "TryStar":
            collect(s.body + s.orelse, mod, out, in_class, soft)
            for h in s.handlers:
                collect(h.body, mod, out, in_class, True)
            collect(s.finalbody, mod, out, in_class, soft)
        elif isinstance(s, (ast.With, ast.For, ast.While)):
            collect(s.body, mod, out, in_class, soft)
        elif isinstance(s, ast.Delete):
            for t in s.targets:
                if isinstance(t, ast.Name) and not soft:
                    out.pop(t.id, None)


class Python:
    """Every module of one version, with names resolved across files."""
    def __init__(self, files, uses, report, label, keep_names=None):
        self.mods, self.by_path, self._exp, self._info = {}, {}, {}, {}
        self.bad = []
        paths = [p for p in files if p.endswith((".py", ".pyi")) and uses(p)]
        have = set(paths)
        paths = [p for p in paths if not (p.endswith(".pyi") and p[:-1] in have)]
        self.names = self.name_modules(paths, keep_names or {})
        for p in paths:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    tree = ast.parse(files[p])
            except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
                self.bad.append(p)
                report.unread.append(f"{p} ({label}): {type(e).__name__}: {getattr(e, 'msg', e)}, line {getattr(e, 'lineno', '?')}")
                continue
            m = Mod(self.names[p], p, tree, files[p].decode("utf-8", "replace"), uses(p))
            m.open = any(isinstance(s, FUNCS) and s.name == "__getattr__" for s in tree.body) or any(
                isinstance(x, ast.Call) and dotted(x.func) in ("globals", "exec", "vars", "lazy.attach", "lazy_loader.attach") for s in tree.body
                if not isinstance(s, FUNCS + (ast.ClassDef,)) for x in ast.walk(s))
            collect(tree.body, m, m.binds)
            m.open = m.open or "__getattr__" in m.binds
            self.mods[m.name] = self.by_path[p] = m
        for m in self.mods.values():
            self.read_all(m)

    @staticmethod
    def name_modules(paths, keep):
        pk = {p.rsplit("/", 1)[0] if "/" in p else "" for p in paths if p.rsplit("/", 1)[-1].startswith("__init__.")}
        out, used = {}, {}
        for p in sorted(paths):
            parts = p.rsplit(".", 1)[0].split("/")
            dirs, stem = parts[:-1], parts[-1]
            i = len(dirs)
            while i and "/".join(dirs[:i]) in pk:
                i -= 1
            if i == len(dirs):                       # not inside a package: use the path, minus a src/ folder
                i = dirs.index("src") + 1 if "src" in dirs else 0
            name = ".".join(dirs[i:] + ([] if stem == "__init__" else [stem])) or stem
            name = keep.get(p, name)
            if name in used and used[name] != p:     # two packages with one name in a monorepo
                name = "/".join(dirs[:i]) + ":" + name
            used[name] = p
            out[p] = name
        return out

    def module(self, frm, level, name):
        if level:
            d = frm.dir.split("/") if frm.dir else []
            if level - 1 > len(d):
                return None
            base = "/".join(d[:len(d) - (level - 1)] + (name.split(".") if name else []))
            for c in (base + ".py", base + "/__init__.py", base + ".pyi", base + "/__init__.pyi"):
                if c.lstrip("/") in self.by_path:
                    return self.by_path[c.lstrip("/")]
            return None
        return self.mods.get(name)

    def read_all(self, m):
        for s in m.tree.body:
            if isinstance(s, (ast.Assign, ast.AnnAssign)):
                t = s.targets[0] if isinstance(s, ast.Assign) else s.target
                if isinstance(t, ast.Name) and t.id == "__all__" and s.value is not None:
                    m.all = []
                    self.grow_all(m, s.value)
            elif isinstance(s, ast.AugAssign) and isinstance(s.target, ast.Name) and s.target.id == "__all__":
                m.all = m.all or []
                self.grow_all(m, s.value)
            elif isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and dotted(s.value.func).startswith("__all__."):
                m.all, op, arg = m.all or [], s.value.func.attr, (s.value.args or [None])[0]
                if op == "extend":
                    self.grow_all(m, arg)
                elif literal(arg)[0] and op == "append":
                    m.all.append(literal(arg)[1])
                elif literal(arg)[0] and op == "remove":
                    m.all = [x for x in m.all if x != literal(arg)[1]]
                else:
                    m.all_ok = False

    def grow_all(self, m, e):
        ok, v = literal(e)
        if ok and isinstance(v, (list, tuple, set)):
            m.all += [x for x in v if isinstance(x, str)]
        elif isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add):
            self.grow_all(m, e.left)
            self.grow_all(m, e.right)
        elif isinstance(e, (ast.List, ast.Tuple)):
            for x in e.elts:
                if isinstance(x, ast.Starred):
                    self.grow_all(m, x.value)
                elif literal(x)[0]:
                    m.all.append(literal(x)[1])
                else:
                    m.all_ok = False
        elif isinstance(e, ast.Attribute) and e.attr == "__all__":
            b = self.expr(m, e.value)
            if b and b.kind == "module" and b.mod is not m:
                if b.mod.all is None:
                    self.read_all(b.mod)
                m.all += b.mod.all or []
            else:
                m.all_ok = False
        else:
            m.all_ok = False

    def resolve(self, m, name, seen=()):
        """Follow imports, star imports and plain aliases to the definition. None if it isn't there."""
        if (m.name, name) in seen or len(seen) > 40:
            return None
        seen = seen + ((m.name, name),)
        b = m.binds.get(name)
        if b is None:
            for lv, mn in m.stars:
                t = self.module(m, lv, mn)
                if t and t is not m and name in self.exported(t):
                    return self.resolve(t, name, seen)
            if m.is_pkg:
                t = self.module(m, 1, name)
                return t.me if t else None
            return None
        if b.kind == "import":
            lv, mn, item = b.target
            t = self.module(m, lv, mn)
            if item is None:
                return t.me if t else Bind("external", m, b.node, name, text=mn)
            if t:
                if t is m and item == name:          # from . import sub, inside the package itself
                    s = self.module(m, 1, item)
                    return s.me if s else None
                r = self.resolve(t, item, seen)
                if r is None and t.is_pkg:
                    s = self.by_path.get(f"{t.dir}/{item}.py".lstrip("/")) or self.by_path.get(f"{t.dir}/{item}/__init__.py".lstrip("/"))
                    r = s.me if s else None
                if r is None and (t.open or any(not self.module(t, *x) for x in t.stars)):
                    return Bind("external", m, b.node, name, text=f"{t.name}.{item}")
                return r
            return Bind("external", m, b.node, name, text=f"{'.' * lv}{mn}.{item}")
        if b.kind == "const" and isinstance(b.value, (ast.Name, ast.Attribute)) and dotted(b.value) != name:
            r = self.expr(m, b.value, seen)
            if r and r.kind in ("func", "class", "const"):
                return r
        return b

    def expr(self, m, e, seen=()):
        if isinstance(e, ast.Subscript):
            e = e.value
        if isinstance(e, ast.Name):
            return self.resolve(m, e.id, seen)
        if isinstance(e, ast.Attribute):
            b = self.expr(m, e.value, seen)
            if b and b.kind == "module":
                return self.resolve(b.mod, e.attr, seen)
            if b and b.kind == "class":
                return self.info(b).members.get(e.attr)
            if b and b.kind == "external":
                return Bind("external", m, e, e.attr, text=f"{b.text}.{e.attr}")
        return None

    def exported(self, m):
        """{public name: strong?}. A weak name may just be a leftover import or a module variable."""
        if m.name in self._exp:
            return self._exp[m.name]
        out = self._exp[m.name] = {}
        if m.all is not None and m.all_ok:
            out.update((n, True) for n in m.all if not n.startswith("__"))
            return out
        out.update((n, True) for n in m.all or [] if not n.startswith("__"))
        for n, b in m.binds.items():
            if n.startswith("_") or n in out:
                continue
            if b.kind == "import":
                lv, mn, item = b.target
                if b.explicit:
                    out[n] = True
                elif m.is_pkg and item and (lv or mn.split(".")[0] not in STDLIB):
                    t = self.module(m, lv, mn)
                    out[n] = bool(t and (t is m or t.name.startswith(m.name + ".")))
            elif b.kind == "const":
                f = last(dotted(b.value)) if isinstance(b.value, ast.Call) else ""
                if f not in ("getLogger", "get_logger", "TypeVar", "ParamSpec", "TypeVarTuple"):
                    out[n] = n.isupper() or b.ann is not None or n[0].isupper()
            else:
                out[n] = True
        for lv, mn in m.stars:
            t = self.module(m, lv, mn)
            if t and t is not m:
                for n, s in self.exported(t).items():
                    out.setdefault(n, s)
        return out

    def public_modules(self):
        return [m for m in self.mods.values() if m.use == "api" and not any(x.startswith("_") for x in m.name.split(":")[-1].split("."))]

    def info(self, b):
        k = id(b.node)
        if k not in self._info:
            self._info[k] = None
            self._info[k] = Cls(self, b)
        return self._info[k] or Cls(self, b, shallow=True)


ANC = {"StrEnum": ["str", "Enum"], "IntEnum": ["int", "Enum"], "IntFlag": ["int", "Flag", "Enum"], "Flag": ["Enum"], "NamedTuple": ["tuple"],
       "ABC": ["ABCMeta"], "SQLModel": ["BaseModel"], "OrderedDict": ["dict"], "defaultdict": ["dict"], "Counter": ["dict"]}
BORING = {"object", "Generic", "ABC", "ABCMeta", "Protocol", "NamedTuple", "TypedDict", "ReprEnum"}
SAFE_EXTERNAL = BORING | set(ANC) | {"Enum", "BaseModel"}


class Cls:
    """A class with its inherited members, ancestors and constructor signature."""
    def __init__(self, py, b, shallow=False):
        self.py, self.b, self.node, self.mod = py, b, b.node, b.mod
        self.own, self.bases, self.unknown, self.builtin = {}, [], [], []
        self.anc = {b.node.name}
        collect(b.node.body, b.mod, self.own, in_class=True)
        for n, m in list(self.own.items()):
            if m.kind == "const" and isinstance(m.value, ast.Name) and m.value.id in self.own and m.value.id != n:
                self.own[n] = self.own[m.value.id]
        for f in ast.walk(b.node):
            if isinstance(f, FUNCS) and f.args.args:
                me = f.args.args[0].arg
                for x in ast.walk(f):
                    if isinstance(x, ast.Attribute) and isinstance(x.ctx, ast.Store) and isinstance(x.value, ast.Name) and x.value.id == me:
                        a = self.own.setdefault(x.attr, Bind("iattr", b.mod, x, x.attr))
                        a.in_init = a.in_init or f.name in ("__init__", "__post_init__", "__new__")
        for m in self.own.values():
            m.owner = b.node.name
        self.members = dict(self.own)
        if shallow:
            return
        kws = {k.arg: k.value for k in b.node.keywords}
        for e in b.node.bases + ([kws["metaclass"]] if "metaclass" in kws else []):
            r = py.expr(b.mod, e)
            if r is not None and r.kind == "class" and r.node is not b.node:
                c = py.info(r)
                self.bases.append(c)
                self.anc |= c.anc
                self.unknown += c.unknown
                self.builtin += c.builtin
                for n, m in c.members.items():
                    self.members.setdefault(n, m)
                continue
            n = last(r.text) if r is not None and r.kind == "external" else last(dotted(e))
            self.anc |= {n, *ANC.get(n, [])}
            t = getattr(builtins, n, None)
            if isinstance(t, type) and (r is None or r.kind != "external"):
                self.anc |= {c.__name__ for c in t.__mro__}
                self.builtin.append(t)
            elif n not in SAFE_EXTERNAL:
                self.unknown.append(n)

    def lineage(self):
        out = [self]
        for c in self.bases:
            out += [x for x in c.lineage() if x not in out]
        return out

    def style(self):
        for d in self.node.decorator_list:
            n = dotted(d)
            if last(n) == "dataclass" or (n in ("define", "frozen", "mutable", "attr.s", "attrs.define", "attrs.frozen", "attrs.mutable", "attr.define", "attr.frozen", "attr.attrs")):
                return "dataclass", d
        for n in ("BaseModel", "TypedDict", "NamedTuple"):
            if n in self.anc or (n == "BaseModel" and any(u.endswith("BaseModel") for u in self.unknown)):
                return n, None
        return None, None

    def fields(self):
        out = {}
        for c in reversed(self.lineage()):
            st, dec = c.style()
            if not st:
                continue
            total = kwarg_true(next((k.value for k in c.node.keywords if k.arg == "total"), None), True)
            allkw = st in ("BaseModel", "TypedDict") or (isinstance(dec, ast.Call) and kwarg_true(kwarg(dec, "kw_only"), False))
            for s in c.node.body:
                attrib = isinstance(s, ast.Assign) and last(dotted(s.value)) in ("ib", "attrib") and isinstance(s.targets[0], ast.Name)
                if not attrib and not (isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)):
                    continue
                name, ann = (s.targets[0].id, None) if attrib else (s.target.id, s.annotation)
                a = c.mod.text(ann, 400) if ann is not None else ""
                if last(a) == "KW_ONLY":
                    allkw = True
                    continue
                if "ClassVar" in a or (st == "BaseModel" and name.startswith("_")) or name == "model_config":
                    continue
                v, kw, req, dflt = s.value, allkw, s.value is None, s.value
                if isinstance(v, ast.Call) and last(dotted(v)) in ("field", "Field", "ib", "attrib"):
                    if not kwarg_true(kwarg(v, "init"), True):
                        continue
                    kw = kw or kwarg_true(kwarg(v, "kw_only"), False)
                    dflt = kwarg(v, "default") or kwarg(v, "default_factory") or kwarg(v, "factory") or (v.args[0] if v.args else None)
                    req = dflt is None or (isinstance(dflt, ast.Constant) and dflt.value is Ellipsis)
                    ok, al = literal(kwarg(v, "alias")) if kwarg(v, "alias") is not None else (False, None)
                    name = al if ok and isinstance(al, str) else name
                if st == "TypedDict":
                    req = ("Required[" in a and "NotRequired[" not in a) or (total and "NotRequired[" not in a)
                out[name] = Param(name, "kw" if kw else "pos", req, dflt, ann, s.lineno, c.mod)
        return list(out.values())

    def ctor(self):
        """(params or None if unknowable, what they are called, line)"""
        for c in self.lineage():
            for n in ("__init__", "__new__"):
                if n in c.own and c.own[n].kind == "func":
                    return params(c.own[n].node, c.mod, True), "parameter", c.own[n].loc
            if c.style()[0]:
                return c.fields(), "key" if c.style()[0] == "TypedDict" else "field", c.b.loc
        return (None if self.unknown or self.builtin or "Enum" in self.anc else []), "parameter", self.b.loc


def kwarg_true(node, default):
    return default if node is None else bool(getattr(node, "value", default))


class Param:
    def __init__(self, name, kind, required, default, ann, line, mod):
        self.name, self.kind, self.required, self.default, self.ann, self.line, self.mod = name, kind, required, default, ann, line, mod


def params(node, mod, drop_first):
    a, out = node.args, []
    pos = [(x, "posonly") for x in getattr(a, "posonlyargs", [])] + [(x, "pos") for x in a.args]
    gap = len(pos) - len(a.defaults)
    for i, (x, k) in enumerate(pos):
        d = a.defaults[i - gap] if i >= gap else None
        k = "posonly" if x.arg.startswith("__") and not x.arg.endswith("__") else k
        out.append(Param(x.arg, k, d is None, d, x.annotation, x.lineno, mod))
    out = out[1:] if drop_first and pos else out
    if a.vararg:
        out.append(Param(a.vararg.arg, "*", False, None, a.vararg.annotation, a.vararg.lineno, mod))
    for x, d in zip(a.kwonlyargs, a.kw_defaults):
        out.append(Param(x.arg, "kw", d is None, d, x.annotation, x.lineno, mod))
    if a.kwarg:
        out.append(Param(a.kwarg.arg, "**", False, None, a.kwarg.annotation, a.kwarg.lineno, mod))
    return out


# ---------------------------------------------------------------- annotations

SAME = {"List": "list", "Dict": "dict", "Set": "set", "FrozenSet": "frozenset", "Tuple": "tuple", "Type": "type", "Text": "str", "AbstractSet": "Set",
        "AbstractContextManager": "ContextManager", "AbstractAsyncContextManager": "AsyncContextManager"}
ABOVE = {
    "int": {"float", "complex"}, "bool": {"int", "float"}, "float": {"complex"}, "str": {"Sequence", "Iterable", "Collection", "Hashable"},
    "list": {"MutableSequence", "Sequence", "Collection", "Iterable", "Reversible", "Sized"},
    "tuple": {"Sequence", "Collection", "Iterable", "Reversible", "Sized"},
    "dict": {"MutableMapping", "Mapping", "Collection", "Iterable", "Sized"},
    "set": {"MutableSet", "Set", "Collection", "Iterable", "Sized"}, "frozenset": {"Set", "Collection", "Iterable"},
    "Sequence": {"Collection", "Iterable", "Reversible"}, "Mapping": {"Collection", "Iterable"}, "MutableMapping": {"Mapping", "Iterable"},
    "MutableSequence": {"Sequence", "Iterable"}, "Generator": {"Iterator", "Iterable"}, "Iterator": {"Iterable"}, "Collection": {"Iterable", "Sized"},
    "Coroutine": {"Awaitable"}, "AsyncGenerator": {"AsyncIterator", "AsyncIterable"}, "AsyncIterator": {"AsyncIterable"}, "Path": {"PathLike", "PurePath"},
}


def types(e, mod=None, py=None, depth=0):
    """Union members of an annotation as normalised strings, with the project's own type aliases expanded."""
    sub = lambda x: types(x, mod, py, depth + 1)
    if isinstance(e, ast.Constant):
        if isinstance(e.value, str):
            try:
                return sub(ast.parse(e.value, mode="eval").body)
            except SyntaxError:
                return {e.value}
        return {repr(e.value)}
    if isinstance(e, ast.BinOp) and isinstance(e.op, ast.BitOr):
        return sub(e.left) | sub(e.right)
    if isinstance(e, ast.Subscript):
        head = last(dotted(e.value))
        inner = e.slice.value if type(e.slice).__name__ == "Index" else e.slice
        parts = inner.elts if isinstance(inner, ast.Tuple) else [inner]
        if head == "Optional":
            return sub(inner) | {"None"}
        if head == "Union":
            return set().union(*map(sub, parts))
        if head in ("Annotated", "Final", "Required", "NotRequired", "InitVar"):
            return sub(parts[0])
        if head == "Literal":
            return {"Literal[" + dump(p) + "]" for p in parts}
        return {SAME.get(head, head) + "[" + ", ".join("|".join(sorted(sub(p))) for p in parts) + "]"}
    if isinstance(e, (ast.Name, ast.Attribute)):
        b = py.expr(mod, e) if py and depth < 12 else None
        if b and b.kind == "const" and (isinstance(b.value, (ast.Subscript, ast.BinOp)) or (isinstance(b.value, ast.Constant) and isinstance(b.value.value, str))):
            return types(b.value, b.mod, py, depth + 1)
        n = last(dotted(e))
        return {SAME.get(n, n)}
    if isinstance(e, (ast.List, ast.Tuple)):
        return {"[" + ", ".join("|".join(sorted(sub(x))) for x in e.elts) + "]"}
    return {dump(e)}


KIN = {}  # class name: names of its ancestors in the new version


def fits(a, b):
    """Is every value of type a also a b, as far as names can tell?"""
    if a == b or b in ("Any", "object") or b in KIN.get(a, ()) or "Self" in (a, b):
        return True
    ha, _, xa = a.partition("[")
    hb, _, xb = b.partition("[")
    if ha == "Literal":
        return False
    return (ha == hb or hb in ABOVE.get(ha, ())) and (not xa or not xb or xa == xb)


def within(a, b):
    return all(any(fits(x, y) for y in b) for x in a)


def allows(x, xm, xp, y, ym, yp):
    """Does annotation y cover everything annotation x does, either as written or with aliases expanded?"""
    return within(types(x), types(y)) or within(types(x, xm, xp), types(y, ym, yp))


# ---------------------------------------------------------------- Python comparison

HARMLESS = {"property", "cached_property", "staticmethod", "classmethod", "overload", "abstractmethod", "abstractproperty", "wraps", "lru_cache", "cache",
            "override", "final", "deprecated", "setter", "getter", "deleter", "dataclass", "total_ordering", "option", "argument", "runtime_checkable"}
QUIET_DUNDERS = {"__init__", "__new__", "__repr__", "__str__", "__post_init__", "__init_subclass__", "__del__", "__getattr__", "__getattribute__",
                 "__set_name__", "__class_getitem__", "__getstate__", "__setstate__", "__reduce__", "__sizeof__", "__dir__", "__format__", "__setattr__", "__delattr__"}


def is_generator(node):
    todo = list(node.body)
    while todo:
        x = todo.pop()
        if isinstance(x, (ast.Yield, ast.YieldFrom)):
            return True
        if not isinstance(x, FUNCS + (ast.Lambda, ast.ClassDef)):
            todo += ast.iter_child_nodes(x)
    return False


def was_deprecated(node):
    return any(last(dotted(d)) == "deprecated" for d in getattr(node, "decorator_list", [])) or "DeprecationWarning" in (dump(node) or "")


def module_of(py, name):
    """The module that a name such as pkg.mod.Class.method() belongs to."""
    name = name.replace("()", "")
    while name:
        if name in py.mods:
            return py.mods[name]
        name = name.rpartition(".")[0]
    return None


class PyDiff:
    def __init__(self, old, new, report, old_in, new_in):
        self.o, self.n, self.r = old, new, report
        self.old_in, self.new_in = old_in, new_in  # what each version installs
        self.pairs, self.lost, self.renamed, self.gone, self.told = {}, [], {}, set(), set()

    def run(self):
        gone_mods, kept, count, unshipped = [], {}, 0, []
        new_names = {m.name for m in self.n.public_modules()}
        for m in self.o.public_modules():
            w, names = self.n.mods.get(m.name), self.o.exported(m)
            if w is None and self.n.bad and any(self.n.names.get(p) == m.name for p in self.n.bad):
                continue
            if w is not None and w.use != "api":
                w = None
            if w is not None and self.old_in.counts(m.path) and not self.new_in.counts(w.path):
                unshipped.append(m)
            dropped = []
            for n, strong in names.items():
                b = self.o.resolve(m, n)
                if b is None:
                    continue
                count += 1
                full = f"{m.name}.{n}"
                got = self.n.resolve(w, n) if w else None
                if got is None:
                    self.lost.append((b, full, n, strong, m, w))
                else:
                    kept.setdefault(id(b), []).append(full)
                    self.pairs.setdefault((id(b), id(got.node), got.text), (b, got, []))[2].append(full)
                    if w.all is not None and w.all_ok and n not in w.all and (strong or m.all is not None):
                        dropped.append(n)
            if dropped:
                self.r.add("check", m.name, f"{', '.join(dropped[:8])}{' and more' if len(dropped) > 8 else ''} no longer in __all__; 'import *' stops providing "
                           "it, though a direct import still works", f"{m.path}:1", f"{w.path}:{w.binds['__all__'].line if '__all__' in w.binds else 1}")
            if w is None:
                gone_mods.append(m)
        if unshipped:
            names = [m.name for m in unshipped]
            self.r.add("check", names[0], f"{', '.join(names[:6])}{f' and {len(names) - 6} more' if len(names) > 6 else ''} still in the repository, but the packaging no longer seems to install it",
                       f"{unshipped[0].path}:1", f"{self.n.mods[names[0]].path}:1")
        self.r.counts["public Python names"] = count
        for b, w, _ in self.pairs.values():
            if b.kind == w.kind == "class":
                self.renamed[b.node.name] = w.node.name
                self.told.add(id(b.node))
        for m in self.n.mods.values():
            for b in m.binds.values():
                if b.kind == "class":
                    KIN.setdefault(b.node.name, set()).update(self.n.info(b).anc)
        self.removals(gone_mods, kept)
        order = lambda t: (len(self.o.info(t[0]).lineage()) if t[0].kind == "class" else 0)
        for b, w, names in sorted(self.pairs.values(), key=order):
            self.compare(b, w, min(names, key=lambda s: (not self.installed(s), s.count("."), len(s), s)))
        self.additions(new_names)

    def installed(self, name, new=False):
        py, inside = (self.n, self.new_in) if new else (self.o, self.old_in)
        m = module_of(py, name)
        return m is None or inside.counts(m.path)

    def documented(self, docs):
        """A test for names: is it in __all__, in the top-level package or in the docs? docs() returns their text."""
        front, ids, undeclared, text = set(), set(), {}, []
        mods = self.o.public_modules()
        for m in mods:
            top = m.name.split(".")[0]
            door = self.o.mods.get(top)
            if "." not in m.name:
                undeclared[top] = not (m.is_pkg and self.o.exported(m))
            elif door is None:
                undeclared[top] = True
        for m in mods:
            if m.all is not None:
                undeclared[m.name.split(".")[0]] = False
        every = [(f"{m.name}.{n}", m, b) for m in mods for n in self.o.exported(m) for b in [self.o.resolve(m, n)] if b is not None]
        for full, m, b in every:
            if "." not in m.name or m.all is not None:
                ids.add(id(b.node) if b.node is not None else full)
        front = {full for full, m, b in every if id(b.node) in ids or full in ids} | {m.name for m in mods if m.all or "." not in m.name}

        def check(name):
            m = module_of(self.o, name)
            if m is None or undeclared.get(m.name.split(".")[0], True):  # a package that declares nothing public can't have private names
                return True
            parts = name.replace("()", "")
            heads = [parts[:i] for i in range(len(m.name), len(parts) + 1) if i == len(parts) or parts[i] == "."]
            if any(h in front for h in heads):
                return True
            text.extend([] if text else [docs()])
            word = parts[len(m.name) + 1:].split(".")[0]
            w = re.escape(word)
            looks = [r"(?<![\w.])" + re.escape(h) + r"(?!\w)" for h in heads]
            if word:
                own = "_" in word.strip("_") or re.search(r"[a-z][A-Z]", word)  # not an everyday word
                looks.append(rf"(?<!\w){w}(?!\w)" if own else rf"`{w}\b|\bimport\b[^\n]*\b{w}\b|\b{w}\(")
            return any(re.search(x, text[0]) for x in looks)
        return check

    def removals(self, gone_mods, kept):
        whole, moved = {m.name: [] for m in gone_mods}, {}
        for b, full, n, strong, m, w in self.lost:
            left = [p for p in kept.get(id(b), []) if p.count(".") <= full.count(".") and (self.installed(p, True) or not self.installed(full))]
            if m.name in whole:
                whole[m.name].append((n, left, b))
                continue
            if b.kind == "module" and b.mod.name in whole:
                continue                                     # told once, as a removed module
            loc = m.binds[n].loc if n in m.binds else b.loc
            tail = "; it was marked deprecated" if was_deprecated(b.node) else ""
            here = f"{w.path} (no longer there)"
            word = {"func": "function", "class": "class", "const": "constant", "module": "submodule"}.get(b.kind, "name")
            if left:
                moved.setdefault((m.name, min(left, key=len).rsplit(".", 1)[0], here), []).append((n, loc))
            elif w.open or (any(not self.n.module(w, *x) for x in w.stars)):
                self.r.add("check", full, f"{word} not found by reading, but {w.name} adds names while running", loc, here)
            elif not strong:
                self.r.add("check", full, f"{word} no longer in {m.name}; it may never have been meant as public", loc, here)
            else:
                self.r.add("breaking", full, f"{word} removed{self.hint(b, n, w)}{tail}", loc, here)
        for (mod, to, here), ns in moved.items():
            what = ", ".join(n for n, _ in ns[:6]) + (f" and {len(ns) - 6} more" if len(ns) > 6 else "")
            self.r.add("check", mod, f"no longer has {what}, but still importable from {to}; only direct imports of {mod} break", ns[0][1], here)
        for m in gone_mods:
            names = whole[m.name]
            if not names:
                continue
            show = ", ".join(x[0] for x in names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
            if all(x[1] for x in names):
                self.r.add("check", m.name, f"module removed, but everything in it is still importable from {min(names[0][1], key=len).rsplit('.', 1)[0]}; only direct imports of {m.name} break", f"{m.path}:1", f"{m.path} (gone)")
            else:
                self.r.add("breaking", m.name, f"module removed ({show}){self.hint(names[0][2], names[0][0], None)}", f"{m.path}:1", f"{m.path} (gone)")

    def hint(self, b, n, w):
        for m in self.n.public_modules():
            if self.new_in.counts(m.path) and n in self.n.exported(m) and (r := self.n.resolve(m, n)) and r.kind == b.kind:
                return f"; {n} is now at {m.name}.{n}, so re-exporting it from the old place would keep callers working"
        if w is None or b.kind not in ("func", "class"):
            return ""
        fresh = [k for k, x in w.binds.items() if x.kind == b.kind and n != k and b.mod.binds.get(k) is None]
        shape = lambda x: dump(ast.Module(body=x.node.body, type_ignores=[]))
        near = [k for k in fresh if shape(w.binds[k]) == shape(b)]
        if not near:
            words = shape(b).split("(")[:3000]
            near = [k for k in difflib.get_close_matches(n, fresh, 1, 0.6) if difflib.SequenceMatcher(None, words, shape(w.binds[k]).split("(")[:3000], False).ratio() > 0.6]
        if not near:
            return ""
        if near[0].startswith("_"):
            return f"; now private as {near[0]}"
        return f"; looks renamed to {near[0]}, so '{n} = {near[0]}' would keep callers working"

    def additions(self, new_names):
        for m in self.n.public_modules():
            old = self.o.mods.get(m.name)
            if old is None:
                if m.path in self.o.names or not self.n.exported(m):
                    continue
                self.r.add("added", m.name, "new module", None, f"{m.path}:1")
                continue
            for n, strong in self.n.exported(m).items():
                b = self.n.resolve(m, n)
                if strong and b and self.o.resolve(old, n) is None and b.kind not in ("external", "module"):
                    self.r.add("added", f"{m.name}.{n}", f"new {dict(func='function', const='constant').get(b.kind, b.kind)}", None, b.loc)

    def compare(self, o, w, name):
        if o.kind == w.kind == "func":
            self.func(o, w, name + "()", False)
        elif o.kind == w.kind == "class":
            self.cls(o, w, name)
        elif o.kind == w.kind == "const":
            self.const(o, w, name)
        elif "external" in (o.kind, w.kind):
            if o.kind != w.kind or last(o.text) != last(w.text):
                src = f"now comes from {w.text}" if w.kind == "external" else "used to come from another package"
                self.r.add("check", name, f"{src}, which was not compared", o.loc, w.loc)
        elif o.kind != w.kind:
            word = lambda b: {"func": "a function", "class": "a class", "const": "a variable", "module": "a module"}[b.kind]
            unsure = "const" in (o.kind, w.kind) and not literal((o if o.kind == "const" else w).value)[0]
            level = "check" if unsure or (o.kind, w.kind) == ("func", "class") else "breaking"
            why = "; isinstance checks and subclasses break" if (o.kind, w.kind) == ("class", "func") else ""
            self.r.add(level, name, f"was {word(o)}, now {word(w)}{why}", o.loc, w.loc)

    def const(self, o, w, name):
        if o.value is None or w.value is None:
            return
        (a, x), (b, y) = literal(o.value), literal(w.value)
        if a and b and (x != y or type(x) is not type(y)) and not last(name).startswith("__") and last(name).lower() != "version":
            said = f"value changed from {change(o.mod, o.value, w.mod, w.value)}"
            if isinstance(x, str) and isinstance(y, str) and max(len(x), len(y)) > 58:
                said = text_change(x, y)
            if type(x) is type(y) and isinstance(x, (list, tuple, set, dict)) and len(x) + len(y) > 6:
                lost, more = [v for v in x if v not in y], [v for v in y if v not in x]
                said = "; ".join(t for t in ("lost " + brief(lost) if lost else "", "gained " + brief(more) if more else "") if t) or (
                    "different value for " + brief([v for v in x if x[v] != y[v]]) if isinstance(x, dict) and x != y else "order or duplicates changed")
            self.r.add("check", name, said, o.loc, w.loc)
        elif all(isinstance(v, (ast.Subscript, ast.BinOp)) for v in (o.value, w.value)) and not a and not b:
            if types(o.value) != types(w.value) and all(re.match(r"[\w.]+(\[|$)", t) for t in types(o.value) | types(w.value)):
                if not allows(o.value, o.mod, self.o, w.value, w.mod, self.n):
                    self.r.add("check", name, f"type alias changed from {change(o.mod, o.value, w.mod, w.value)}", o.loc, w.loc)

    def func(self, o, w, name, method):
        a, b = o.node, w.node
        decs = lambda x: [dotted(d) for d in x.decorator_list]
        clicky = lambda x: any(last(d) in ("option", "argument") or d.startswith("click.") for d in decs(x.node)) or (
            any(last(d) in ("command", "group") for d in decs(x.node)) and "click" in x.mod.binds)
        if clicky(o) and clicky(w):
            return
        add = lambda lv, msg: self.r.add(lv, name, msg, o.loc, w.loc)
        if isinstance(a, ast.AsyncFunctionDef) != isinstance(b, ast.AsyncFunctionDef):
            now_async = isinstance(b, ast.AsyncFunctionDef)
            plain = a if now_async else b
            awaitable = plain.returns is not None and re.search(r"Awaitable|Coroutine|Future|Task|Async", dump(plain.returns))
            if awaitable:
                add("check", f"changed from {'def to async def' if now_async else 'async def to def'}, with an awaitable return type; confirm 'await' still works")
            else:
                add("breaking", "became async; callers get a coroutine unless they await it" if now_async else "is no longer async; callers that await it fail")
        elif is_generator(a) != is_generator(b):
            add("check", "now a generator: nothing runs until it is iterated, and len() or indexing fail" if is_generator(b) else "no longer a generator; callers using next() or send() may fail")
        if method and o.how != w.how:
            if w.how == "instance":
                add("breaking", f"was a {o.how}method, now needs an instance; calls on the class fail")
            elif o.how == "instance":
                add("check", f"now a {w.how}method; calls on an instance work, passing the instance by hand does not")
        extra = lambda x: [x.mod.text(d, 10 ** 6) for d in x.node.decorator_list if last(dotted(d)) not in HARMLESS and not last(dotted(d)).startswith("_")]
        x, y = extra(o), extra(w)
        if x != y:
            add("check", f"decorators changed from {clip(', '.join(x) or 'none', ', '.join(y) or 'none', 160)}")
        drop = lambda q: method and q.how != "static"
        if len(o.overloads) and w.overloads:
            sigs = lambda q: {dump(f.args) + str(dump(f.returns)) for f in q.overloads}
            n = len(sigs(o) - sigs(w))
            if n:
                add("check", f"{n} typed overload(s) removed or changed; type checkers may reject existing calls")
        elif o.overloads and not w.overloads:
            add("check", "typed overloads removed; type checkers may see a different result type")
        self.sig(params(a, o.mod, drop(o)), params(b, w.mod, drop(w)), name, "parameter", o.loc, w.loc)
        if a.returns is not None and b.returns is not None:
            if not allows(b.returns, w.mod, self.n, a.returns, o.mod, self.o):
                p, q = types(a.returns, o.mod, self.o), types(b.returns, w.mod, self.n)
                more = sorted(t for t in q if not any(fits(t, u) for u in p))
                if within(p, q) and not {"Any", "object"} & q and not any("Literal[" in t for t in more):
                    add("check", f"may now also return {', '.join(more)}")
                else:
                    add("check", f"return type changed from {change(o.mod, a.returns, w.mod, b.returns)}")

    def sig(self, old, new, name, what, oloc, nloc):
        """Which calls that fitted the old signature no longer fit the new one? Returns names reported as gone."""
        gone = set()

        def add(level, msg, p=None, q=None):
            self.r.add(level, name, msg, f"{p.mod.path}:{p.line}" if p else oloc, f"{q.mod.path}:{q.line}" if q else nloc)
        O, N = {p.name: p for p in old if "*" not in p.kind}, {p.name: p for p in new if "*" not in p.kind}
        star = lambda ps, k: next((p for p in ps if p.kind == k), None)
        opos, npos = [p for p in old if p.kind in ("pos", "posonly")], [p for p in new if p.kind in ("pos", "posonly")]
        renamed = {}
        for i, p in enumerate(opos):
            if p.name not in N and i < len(npos) and npos[i].name not in O:
                renamed[p.name] = npos[i]
        # a removal in the middle also lines up a new name at the same index; only trust it when the rest still agrees
        if len(renamed) > 1 and len(opos) != len(npos):
            renamed = {k: v for k, v in renamed.items() if v.required == O[k].required}
        taken = {q.name for q in renamed.values()}
        reorder = [p for p in opos if p.name in N]
        order_new = [p.name for p in npos if p.name in O and O[p.name] in opos]
        order_old = [p.name for p in reorder if N[p.name] in npos]
        if order_old != order_new:
            i = next(i for i, (x, y) in enumerate(zip(order_old, order_new)) if x != y)
            j = len(order_old) - next(i for i, (x, y) in enumerate(zip(order_old[::-1], order_new[::-1])) if x != y)
            add("breaking", f"{what}s reordered: {', '.join(order_old[i:j])} is now {', '.join(order_new[i:j])}; positional calls pass the wrong values")
        removed_before = [p for p in opos if p.name not in N and p.name not in renamed]
        for p in O.values():
            q = N.get(p.name)
            soft = "check" if p.name.startswith("_") else "breaking"
            if q is None:
                if p.name in renamed:
                    q = renamed[p.name]
                    if p.kind != "posonly":
                        gone.add(p.name)
                        if star(new, "**"):
                            add("check", f"{what} '{p.name}' renamed to '{q.name}'; the old keyword now lands in **{star(new, '**').name}", p, q)
                        else:
                            add(soft, f"{what} '{p.name}' renamed to '{q.name}'; calls using {p.name}= fail", p, q)
                    self.typed(p, q, name, what)
                    continue
                gone.add(p.name)
                caught = (star(new, "**") if p.kind != "posonly" else None) or (star(new, "*") if p.kind in ("pos", "posonly") else None)
                if caught:
                    add("check", f"{what} '{p.name}' removed, but {caught.kind}{caught.name} still accepts it; confirm it is used there", p)
                else:
                    after = p in opos and any(x.name in N and N[x.name] in npos for x in opos[opos.index(p) + 1:])
                    add(soft, f"{what} '{p.name}' removed" + ("; later positional arguments shift" if after else ""), p)
                continue
            if p.kind in ("pos", "posonly") and q.kind == "kw":
                add(soft if not star(new, "*") else "check", f"{what} '{p.name}' is now keyword-only; positional calls fail", p, q)
            elif p.kind in ("pos", "kw") and q.kind == "posonly":
                add("breaking", f"{what} '{p.name}' is now positional-only; calls using {p.name}= fail", p, q)
            elif p.kind == "kw" and q.kind == "pos":
                add("added", f"{what} '{p.name}' can now also be passed by position", p, q)
            if q.required and not p.required:
                add(soft, f"{what} '{p.name}' lost its default and is now required", p, q)
            elif p.required and not q.required:
                add("added", f"{what} '{p.name}' is now optional", p, q)
            self.typed(p, q, name, what)
        for i, q in enumerate(new):
            if "*" in q.kind or q.name in O or q.name in taken:
                if q.name in O and q in npos and O[q.name].kind == "kw" and any(x in npos[npos.index(q) + 1:] for x in map(N.get, [p.name for p in opos])):
                    add("breaking", f"{what} '{q.name}' was keyword-only and now sits before existing positional ones; positional calls shift", O[q.name], q)
                continue
            before = next((x for x in npos[npos.index(q) + 1:] if x.name in O and O[x.name] in opos and not x.name.startswith("_")), None) if q in npos else None
            if q.required:
                at = npos.index(q) if q in npos else len(opos)
                need = sum(x.required for x in npos)
                silent = at < len(opos) and need <= len(opos) and not removed_before and not any(
                    x.kind == "kw" and x.required and x.name not in O for x in new)
                if silent:                                   # enough values by position still satisfies the new signature
                    add("breaking", f"new required {what} '{q.name}' takes the place of '{opos[at].name}': SILENT WRONG VALUE, a call passing {need} or more values by position "
                        f"still runs but stores '{opos[at].name}' in '{q.name}'; existing calls with fewer values fail. Giving it a default and placing it last keeps both working", None, q)
                else:
                    add("breaking", f"new required {what} '{q.name}'; existing calls fail. A default{', placed last,' if q in npos else ''} would keep them working", None, q)
            elif before is not None and not removed_before:
                add("breaking", f"new {what} '{q.name}' inserted before '{before.name}'; positional calls pass the wrong values. Placing it last keeps them working", None, q)
            elif q in npos and star(old, "*") and opos == npos[:len(opos)]:
                add("check", f"new {what} '{q.name}' takes a value that used to go to *{star(old, '*').name}", None, q)
            elif star(old, "**"):
                add("check", f"new {what} '{q.name}' takes a keyword that used to go to **{star(old, '**').name}", None, q)
            else:
                add("added", f"new optional {what} '{q.name}'", None, q)
        for k, word in (("*", "extra positional"), ("**", "extra keyword")):
            if star(old, k) and not star(new, k):
                add("breaking", f"{k}{star(old, k).name} removed; calls passing {word} arguments fail", star(old, k))
        return gone

    def typed(self, p, q, name, what):
        loc = (f"{p.mod.path}:{p.line}", f"{q.mod.path}:{q.line}")
        if p.default is not None and q.default is not None and dump(p.default) != dump(q.default) and not p.required and not q.required:
            self.r.add("check", name, f"default of '{p.name}' changed from {change(p.mod, p.default, q.mod, q.default)}; callers who leave it out get the new one", *loc)
        if p.ann is None or q.ann is None:
            return
        if p.name.startswith("_") or allows(p.ann, p.mod, self.o, q.ann, q.mod, self.n):
            return
        verb = "narrowed" if allows(q.ann, q.mod, self.n, p.ann, p.mod, self.o) else "changed"
        self.r.add("check", name, f"type of '{p.name}' {verb} from {change(p.mod, p.ann, q.mod, q.ann)}", *loc)

    def cls(self, o, w, name):
        a, b = self.o.info(o), self.n.info(w)
        add = lambda lv, msg, x=o, y=w, n=name: self.r.add(lv, n, msg, x.loc if x else None, y.loc if y else None)
        enum = "Enum" in a.anc
        lost = {x for x in a.anc - b.anc - BORING if x != a.node.name and not x.startswith("_") and self.renamed.get(x) not in b.anc}
        for c in a.bases:                                    # already told on the base class itself
            if id(c.node) in self.told and self.renamed.get(c.node.name, c.node.name) in b.anc:
                lost -= c.anc
        fresh = [u for u in b.unknown if u not in a.unknown]
        folded = set()
        top = {x for x in lost if not any(x in c.anc and c.node.name in lost and c.node.name != x for c in a.lineage())}
        for x in sorted(top):
            mine = {n for n, m in a.members.items() if m.owner == x and n not in b.members and not n.startswith("_")}
            folded |= mine
            loses = f", and loses {', '.join(sorted(mine)[:6])}" if mine else ""
            if fresh:
                add("check", f"no longer lists {x} as a base; {', '.join(fresh)} may still inherit from it{loses}")
            else:
                add("breaking", f"no longer inherits from {x}; isinstance and except checks on it stop matching{loses}")
        op, what, ol = a.ctor()
        np, what2, nl = b.ctor()
        gone, fielded = set(), set()
        if not enum and op is not None and np is not None:
            gone = self.sig(op, np, name + ("()" if what != "key" else ""), what if what == what2 else "parameter", ol, nl)
            fielded = {p.name for p in op} & {p.name for p in np} if what != "parameter" and what2 != "parameter" else set()
        elif not enum and np and any(p.required for p in np):
            add("check", f"now defines its own constructor, which needs {', '.join(p.name for p in np if p.required)}")
        self.data_flags(a, b, add)
        dynamic = "__getattr__" in b.members
        for n, m in a.members.items():
            dunder = n.startswith("__") and n.endswith("__")
            if n in ("Meta", "Config", "model_config") or n in gone or n in folded or id(m) in self.gone:
                continue
            if dunder and (n in QUIET_DUNDERS or m.kind != "func") or n.startswith("_") and not dunder or m.kind == "iattr" and not m.in_init:
                continue
            x, full = b.members.get(n), f"{name}.{n}"
            if x is not None:
                if n not in fielded:
                    self.member(m, x, full, enum)
                continue
            self.gone.add(id(m))
            word = "enum member" if enum and m.kind == "const" else {"func": "method", "prop": "property", "iattr": "instance attribute", "class": "nested class"}.get(m.kind, "attribute")
            here = f"{w.loc} (class)"
            if dunder and hasattr(object, n):
                self.r.add("check", full, f"{n} removed; objects fall back to Python's default for it", m.loc, here)
            elif any(hasattr(t, n) for t in b.builtin):
                continue
            elif b.unknown or dynamic:
                src = "__getattr__" if dynamic else ", ".join(dict.fromkeys(b.unknown))
                self.r.add("check", full, f"{word} no longer defined here; confirm {src} still provides it", m.loc, here)
            elif m.kind == "iattr":
                self.r.add("check", full, f"{word} is no longer set; code reading it fails", m.loc, here)
            else:
                near = [k for k, v in b.own.items() if v.kind == m.kind == "func" and k not in a.members and [dump(s) for s in v.node.body] == [dump(s) for s in m.node.body]]
                self.r.add("breaking", full, f"{word} removed" + (f"; looks renamed to {near[0]}, so keeping {n} as an alias would keep callers working" if near else "") + ("; it was marked deprecated" if was_deprecated(m.node) else ""), m.loc, here)
        abstract = lambda m: m.kind in ("func", "prop") and any(last(dotted(d)).startswith("abstract") for d in getattr(m.node, "decorator_list", []))
        for n, m in b.members.items():
            was = a.members.get(n)
            if abstract(m) and "ABCMeta" in b.anc and not (was and abstract(was)):
                if id(m) not in self.gone:
                    self.gone.add(id(m))
                    self.r.add("breaking", f"{name}.{n}", "new abstract method; existing subclasses can't be created until they add it", (was or o).loc, m.loc)
            elif was is None and n in b.own and not n.startswith("_") and m.kind != "iattr" and n not in {p.name for p in np or []}:
                self.r.add("added", f"{name}.{n}", "new " + ("enum member" if enum and m.kind == "const" else {"func": "method", "prop": "property", "class": "nested class"}.get(m.kind, "attribute")), None, m.loc)
        if "__eq__" in b.own and "__hash__" not in b.own and "__eq__" not in a.members and not b.style()[0]:
            add("check", "now defines __eq__ without __hash__, so instances can't go in sets or be dict keys", o, b.own["__eq__"])
        if enum:
            self.enum_values(a, b, name)

    def data_flags(self, a, b, add):
        (s, d), (t, e) = a.style(), b.style()
        if s != "dataclass":
            return
        if t != "dataclass":
            return add("check", "is no longer a dataclass; asdict(), generated == and repr are gone unless written by hand")
        flag = lambda x, k: isinstance(x, ast.Call) and kwarg_true(kwarg(x, k), False) or (k == "frozen" and last(dotted(x)) == "frozen")
        if flag(e, "frozen") and not flag(d, "frozen"):
            add("breaking", "is now frozen; code that sets its fields fails")
        if flag(d, "order") and not flag(e, "order"):
            add("breaking", "lost order=True; sorting and < fail")
        if flag(e, "slots") and not flag(d, "slots"):
            add("check", "now uses slots; code that sets extra attributes fails")

    def enum_values(self, a, b, name):
        def values(c):
            out, n = {}, 0
            for k, m in c.own.items():
                if m.kind != "const" or m.value is None or k.startswith("_"):
                    continue
                ok, v = literal(m.value)
                if not ok and last(dotted(m.value)) == "auto" and not ({"str", "Flag"} & c.anc):
                    ok, v = True, n + 1
                if ok:
                    out[k] = v
                    n = v if isinstance(v, int) else n
            return out
        x, y = values(a), values(b)
        for k in x:
            if k in y and x[k] != y[k]:
                self.r.add("check", f"{name}.{k}", f"enum value changed from {clip(repr(x[k]), repr(y[k]))}; stored values and lookups by value break", a.own[k].loc, b.own[k].loc)

    def member(self, o, w, name, enum):
        if o is w:
            return
        add = lambda lv, msg: self.r.add(lv, name, msg, o.loc, w.loc)
        k = (o.kind, w.kind)
        if k == ("func", "func"):
            self.func(o, w, name + "()", True)
        elif k == ("class", "class"):
            self.cls(o, w, name)
        elif k == ("prop", "func"):
            add("breaking", "was a property, now a method; reading it gives a function instead of the value")
        elif k == ("func", "prop"):
            add("breaking", "was a method, now a property; calls with () fail")
        elif k == ("prop", "prop"):
            if o.setter and not w.setter:
                add("breaking", "can no longer be assigned; its setter was removed")
            ra, rb = getattr(o.node, "returns", None), getattr(w.node, "returns", None)
            if ra is not None and rb is not None and not allows(rb, w.mod, self.n, ra, o.mod, self.o):
                add("check", f"type changed from {change(o.mod, ra, w.mod, rb)}")
        elif w.kind == "prop":
            if not w.setter:
                add("check", "was a plain attribute, now a read-only property; code that sets it fails")
        elif k == ("const", "func"):
            ok = o.value is None or not literal(o.value)[0]
            add("check" if ok else "breaking", "was an attribute, now a method")
        elif o.kind == "func":
            add("check", "was a method, now an attribute; confirm it can still be called the same way")
        elif k == ("const", "const") and not enum:
            self.const(o, w, name)
            if o.ann is not None and w.ann is not None and types(o.ann) != types(w.ann) and types(o.ann, o.mod, self.o) != types(w.ann, w.mod, self.n):
                add("check", f"type changed from {change(o.mod, o.ann, w.mod, w.ann)}")


# ---------------------------------------------------------------- command lines

class Arg:
    def __init__(self, opts, call, m, lib):
        g = lambda k: kwarg(call, k)
        lit = lambda k: literal(g(k))[1] if g(k) is not None else None
        self.loc, self.mod = f"{m.path}:{call.lineno}", m
        self.positional = not any(o.startswith("-") for o in opts) or (lib == "click" and call_name(call) == "argument")
        action = lit("action") or last(dotted(g("action"))) if g("action") is not None else ""
        self.dynamic_action = g("action") is not None and not isinstance(lit("action"), str) and action != "BooleanOptionalAction"
        flat = []
        for o in opts:
            flat += [x.strip() for x in o.split("/")] if lib == "click" and not self.positional else [o]
        if action == "BooleanOptionalAction":
            flat += ["--no-" + o[2:] for o in flat if o.startswith("--")]
        self.opts = [o for o in flat if o.startswith("-")] if not self.positional else flat[:1]
        self.dest = lit("dest") or next((o for o in flat if not o.startswith("-")), None) or max(self.opts, key=len).lstrip("-").replace("-", "_")
        self.nargs, self.default, self.type = g("nargs"), g("default"), g("type")
        self.flag = action.startswith("store_") or action in ("count", "help", "version", "BooleanOptionalAction") or bool(lit("is_flag") or lit("count")) or (lib == "click" and any("/" in o for o in opts))
        n = lit("nargs")
        if self.positional:
            self.required = (n not in ("?", "*", -1, "...")) and lit("required") is not False and not (lib == "click" and self.default is not None)
        else:
            self.required = bool(lit("required")) and self.default is None
        ch = g("choices")
        if lib == "click" and self.type is not None and last(dotted(self.type)) == "Choice" and isinstance(self.type, ast.Call) and self.type.args:
            ch, self.type = self.type.args[0], None
        ok, v = literal(ch) if ch is not None else (False, None)
        self.choices = list(v) if ok and isinstance(v, (list, tuple, set, dict)) else None
        self.has_choices = ch is not None
        self.label = "argument " + self.opts[0] if self.positional else max(self.opts, key=len)


def call_name(c):
    return last(dotted(c.func))


class Args(list):
    """The options of one command, plus {parser: does it accept shortened flags?} for each parser seen."""
    def __init__(self):
        super().__init__()
        self.parsers = {}

    def saw(self, call):
        k = kwarg(call, "allow_abbrev")
        self.parsers[id(call)] = kwarg(call, "parents") is None and (k is None or literal(k) == (True, True))

    def shortened(self, flag):
        """The option argparse picks for a flag it doesn't know, if exactly one new flag starts with it."""
        if list(self.parsers.values()) != [True] or not re.match(r"--.", flag):
            return None
        hits = [(o, a) for a in self for o in a.opts if not a.positional and o.startswith(flag)]
        return hits[0] if len(hits) == 1 and not "--help".startswith(flag) else None


def commands(m, report):
    """{command path: (line, [Arg])} for one file."""
    out = {}
    vague = 0

    def cmd(name, line):
        return out.setdefault(name, (line, Args()))

    def scan(body, env):
        nonlocal vague

        def where(e):
            """Which command does this parser expression belong to?"""
            if isinstance(e, ast.Name):
                return env.get(e.id, "")
            if isinstance(e, ast.Attribute):
                return env.get(dotted(e), "")
            if isinstance(e, ast.Call):
                n = call_name(e)
                if n == "add_parser" and isinstance(e.func, ast.Attribute):
                    up = where(e.func.value)
                    ok, v = literal(e.args[0]) if e.args else (False, None)
                    c = f"{up} {v if ok else '(name set in code)'}".strip()
                    cmd(c, e.lineno)[1].saw(e)
                    al = literal(kwarg(e, "aliases"))[1] if kwarg(e, "aliases") is not None else None
                    for x in al or []:
                        out.setdefault(f"{up} {x}".strip(), out[c])
                    return c
                if n == "ArgumentParser":
                    cmd("", e.lineno)[1].saw(e)
                    return ""
                if isinstance(e.func, ast.Attribute):
                    return where(e.func.value)
            return ""
        nested, nodes, todo = [], [], list(body)
        while todo:
            x = todo.pop()
            if isinstance(x, FUNCS + (ast.ClassDef,)):
                nested.append(x)
                continue
            if isinstance(x, (ast.Assign, ast.Call, ast.With)):
                nodes.append(x)
            todo += ast.iter_child_nodes(x)
        # an assignment is handled after the call inside it, and before the next line
        for x in sorted(nodes, key=lambda x: (x.lineno, isinstance(x, ast.Assign), x.col_offset)):
            if isinstance(x, ast.Assign):
                if isinstance(x.value, ast.Call) and call_name(x.value) in ("ArgumentParser", "add_parser", "add_subparsers", "add_argument_group", "add_mutually_exclusive_group"):
                    for t in x.targets:
                        env[dotted(t)] = where(x.value)
            elif isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute):
                if x.func.attr == "add_parser":
                    where(x)
                elif x.func.attr == "add_argument":
                    opts = [literal(a)[1] for a in x.args]
                    if not opts and kwarg(x, "dest") is not None:
                        opts = [literal(kwarg(x, "dest"))[1]]
                    if opts and all(isinstance(o, str) and o for o in opts):
                        cmd(where(x.func.value), x.lineno)[1].append(Arg(opts, x, m, "argparse"))
                    else:
                        vague += 1
        for x in nested:
            scan(x.body, dict(env))
    if ".add_argument" in m.src or "ArgumentParser" in m.src:
        scan(m.tree.body, {})
    if re.search(r"^\s*(import|from)\s+(rich_)?click\b", m.src, re.M):
        vague += click_commands(m, cmd)
    if vague:
        report.note(f"{m.path}: {vague} command-line option(s) are built in code and were not compared")
    return out


def click_commands(m, cmd):
    vague, group = 0, {}
    for f in [x for x in ast.walk(m.tree) if isinstance(x, FUNCS)]:
        decs = [d for d in f.decorator_list]
        head = next((d for d in decs if last(dotted(d)) in ("command", "group")), None)
        opts = [d for d in decs if isinstance(d, ast.Call) and last(dotted(d)) in ("option", "argument")]
        if head is None and not opts:
            continue
        name = f.name.replace("_", "-")
        if isinstance(head, ast.Call):
            v = head.args[0] if head.args else kwarg(head, "name")
            if v is not None:
                ok, x = literal(v)
                name = x if ok and isinstance(x, str) else "(name set in code)"
        up = dotted(head).rsplit(".", 1)[0] if head is not None and "." in dotted(head) else ""
        path = f"{group[up]} {name}" if up in group else name
        if head is not None and last(dotted(head)) == "group":
            group[f.name] = path
        args = cmd(path, f.lineno)[1]
        for d in opts:
            names = [literal(a)[1] for a in d.args]
            if names and all(isinstance(o, str) and o for o in names):
                args.append(Arg(names, d, m, "click"))
            else:
                vague += 1
    return vague


def cli_diff(old, new, r):
    A = {m.path: commands(m, r) for m in old.mods.values()}
    B = {m.path: commands(m, r) for m in new.mods.values()}
    flags = lambda args: {o for a in args if not a.positional for o in a.opts}
    r.counts["command-line options"] = sum(len(x[1]) for f in A.values() for x in f.values())
    for path, cmds in A.items():
        use = old.by_path[path].use
        prog = path.rsplit("/", 1)[-1] if not path.endswith("__main__.py") else path.split("/")[-2] if "/" in path else path
        soften = lambda lv: "check" if use == "cli" and lv == "breaking" else lv
        add = lambda lv, c, msg, a=None, b=None: r.add(soften(lv), f"{prog} {c}".strip(), msg, a, b)
        mine, extra = B.get(path, {}), {}
        if path in new.bad:
            continue
        for c, (line, args) in cmds.items():
            got = mine.get(c)
            if got is None:
                pool = [(len(flags(args) & flags(y[1])) + (k == c and k != "") * 5, p, k) for p, f in B.items() for k, y in f.items() if k == c or c == "" or not mine]
                pool = [x for x in pool if x[0] and (x[2] == c or x[2] not in cmds or x[1] != path)]
                if pool:
                    _, p, k = max(pool)
                    got = B[p][k]
                elif c in mine or (len(cmds) == len(mine) == 1 and " " not in c):
                    got = next(iter(mine.values()))
            if got is None:
                if not c and not args:
                    continue
                here = path if path in B else f"{path} (gone)"
                if c:
                    add("breaking", c, "command removed", f"{path}:{line}", here)
                else:
                    add("breaking", c, f"command line removed ({', '.join(a.label for a in args[:6])})", f"{path}:{line}", here)
                continue
            extra[c] = got
            one_command(args, got, add, c, path, line, A, B, flags)
        for c, (line, args) in mine.items():
            if c and c not in cmds and not any(v[0] == line and v[1] is args for v in extra.values()):
                add("added", c, "new command", None, f"{path}:{line}")


def one_command(old, got, add, c, path, line, A, B, flags):
    nline, new = got
    npath = new[0].mod.path if new else path
    O, N = [a for a in old if not a.positional], [a for a in new if not a.positional]
    used = set()
    for a in O:
        b = next((x for x in N if set(x.opts) & set(a.opts)), None)
        if b is None:                                          # moved into a shared helper in another file?
            for p, f in B.items():
                if a.opts[0] in flags([y for x in f.values() for y in x[1]]) and a.opts[0] not in flags([y for x in A.get(p, {}).values() for y in x[1]]):
                    b = next(y for x in f.values() for y in x[1] if a.opts[0] in y.opts)
        if b is None:
            hit = next((h for h in map(new.shortened, a.opts) if h), None)
            if hit and hit[1].flag == a.flag and id(hit[1]) not in used:
                b = hit[1]
        if b is None:
            same = next((x for x in N if x.dest == a.dest), None) or next((x for x in N if x.flag == a.flag and not flags([x]) & flags(old)
                         and difflib.SequenceMatcher(None, x.label, a.label).ratio() > 0.75), None)
            if same:
                used.add(id(same))
            add("breaking", c, f"option {'/'.join(a.opts)} removed" + (f"; looks renamed to {same.label}, so keep both spellings" if same else ""), a.loc, same.loc if same else f"{npath}:{nline}")
            continue
        used.add(id(b))
        short = [o for o in a.opts if o not in b.opts]
        elsewhere = flags(N)
        for o in short:
            hit = new.shortened(o)
            if hit and hit[1] is b:
                moved = f", but the parsed value moves from args.{a.dest} to args.{b.dest}" if a.dest != b.dest else ""
                add("check", c, f"{o} is gone but still works on the command line, because argparse accepts it as short for {hit[0]}{moved}; "
                    f"it stops working once another flag starts with {o}", a.loc, b.loc)
            elif o not in elsewhere:
                add("breaking", c, f"spelling {o} of {a.label} removed", a.loc, b.loc)
            else:
                add("breaking", c, f"{o} no longer means {a.label}", a.loc, b.loc)
        if b.required and not a.required:
            add("breaking", c, f"option {b.label} is now required", a.loc, b.loc)
        if a.flag != b.flag:
            unsure = a.dynamic_action or b.dynamic_action
            add("check" if unsure else "breaking", c, f"option {b.label} " + ("no longer takes a value" if b.flag else "now needs a value"), a.loc, b.loc)
        same_values(a, b, add, c)
    P, Q = [a for a in old if a.positional], [a for a in new if a.positional]
    for i, a in enumerate(P):
        if i >= len(Q):
            add("breaking", c, f"{a.label} removed", a.loc, f"{npath}:{nline}")
            continue
        if a.opts != Q[i].opts and a.opts[0] in [q.opts[0] for q in Q]:
            add("breaking", c, f"arguments reordered: {' '.join(p.opts[0] for p in P)} is now {' '.join(q.opts[0] for q in Q)}", P[0].loc, Q[0].loc)
            break
        if Q[i].required and not a.required:
            add("breaking", c, f"{Q[i].label} is now required", a.loc, Q[i].loc)
        same_values(a, Q[i], add, c)
    for q in Q[len(P):]:
        add("breaking" if q.required else "added", c, f"new {'required' if q.required else 'optional'} {q.label}", f"{path}:{line}", q.loc)
    for b in N:
        if id(b) not in used and not flags([b]) & flags(old):
            add("breaking" if b.required else "added", c, f"new {'required ' if b.required else ''}option {b.label}", f"{path}:{line}" if b.required else None, b.loc)


def same_values(a, b, add, c):
    if a.choices is not None and b.choices is not None:
        lost, more = [x for x in a.choices if x not in b.choices], [x for x in b.choices if x not in a.choices]
        if lost:
            add("breaking", c, f"{b.label} no longer accepts {', '.join(map(str, lost))}", a.loc, b.loc)
        if more:
            add("added", c, f"{b.label} also accepts {', '.join(map(str, more))}", a.loc, b.loc)
    elif b.has_choices and not a.has_choices:
        add("check", c, f"{b.label} is now limited to a fixed set of values", a.loc, b.loc)
    text = lambda x, n: x.mod.text(n, 10 ** 6) if n is not None else "none"
    for k, word in (("default", "default"), ("type", "type"), ("nargs", "number of values")):
        x, y = getattr(a, k), getattr(b, k)
        if k == "type":
            x, y = (None if n is not None and dotted(n) == "str" else n for n in (x, y))
        if k == "default":                                     # default=None and leaving it out are the same
            x, y = (None if isinstance(n, ast.Constant) and n.value is None else n for n in (x, y))
        if dump(x) != dump(y) and not (k == "type" and (a.has_choices or b.has_choices)):
            add("check", c, f"{word} of {b.label} changed from {clip(text(a, x), text(b, y))}", a.loc, b.loc)


# ---------------------------------------------------------------- JSON, OpenAPI, JSON Schema

def json_lines(text):
    """{path tuple: line} for a valid JSON document."""
    out, stack, line, value_key = {(): 1}, [], 1, None
    for t in re.finditer(r'"(?:[^"\\]|\\.)*"|[{}\[\],:]|\n|[^\s{}\[\],:"]+', text):
        t = t.group()
        if t == "\n":
            line += 1
        elif t in "}]":
            stack.pop()
        elif t == ",":
            if stack[-1][0] == "[":
                stack[-1][2] += 1
            else:
                stack[-1][3] = True
        elif t == ":":
            stack[-1][3] = False
        elif stack and stack[-1][0] == "{" and stack[-1][3]:
            stack[-1][2] = json.loads(t)
            out[stack[-1][1] + (stack[-1][2],)] = line
        else:
            path = stack[-1][1] + (stack[-1][2],) if stack else ()
            out.setdefault(path, line)
            if t in "{[":
                stack.append([t, path, 0 if t == "[" else None, True])
    return out


class Doc:
    def __init__(self, path, raw):
        self.path, text = path, raw.decode("utf-8-sig")
        self.data, self._text, self._lines = json.loads(text), text, None

    def loc(self, at):
        if self._lines is None:
            self._lines = json_lines(self._text)
        at = tuple(at)
        while at and at not in self._lines:
            at = at[:-1]
        return f"{self.path}:{self._lines[at]}"

    def follow(self, at):
        """Node at a path, following local $ref. Returns (path, node)."""
        for _ in range(30):
            n = self.data
            for k in at:
                try:
                    n = n[k]
                except (KeyError, IndexError, TypeError):
                    return at, None
            ref = n.get("$ref") if isinstance(n, dict) else None
            if not isinstance(ref, str) or not ref.startswith("#/"):
                return at, n
            at = tuple(x.replace("~1", "/").replace("~0", "~").replace("%7B", "{").replace("%7D", "}") for x in ref[2:].split("/"))
        return at, None

    def schema(self, at, depth=0):
        """Flat view of a schema: {'types', 'props', 'required', ...}, with allOf merged and null pulled out."""
        at, n = self.follow(at)
        out = {"at": at, "types": None, "null": False, "props": {}, "required": set(), "items": None, "enum": None, "format": None, "alts": None, "closed": False, "node": n, "extra": None}
        if not isinstance(n, dict) or depth > 12:
            return out
        for i, _ in enumerate(n.get("allOf") or []):
            s = self.schema(at + ("allOf", i), depth + 1)
            for k in ("types", "items", "enum", "format", "alts", "extra"):
                out[k] = s[k] if s[k] is not None else out[k]
            out["props"].update(s["props"])
            out["required"] |= s["required"]
            out["null"] |= s["null"]
            out["closed"] |= s["closed"]
        for key in ("anyOf", "oneOf"):
            alts = n.get(key)
            if isinstance(alts, list):
                real = [i for i, x in enumerate(alts) if not (isinstance(x, dict) and x.get("type") == "null")]
                nul = len(real) < len(alts)
                if len(real) == 1:
                    s = self.schema(at + (key, real[0]), depth + 1)
                    return {**s, "null": s["null"] or nul}
                out["alts"] = {json.dumps(self.follow(at + (key, i))[1], sort_keys=True) if "$ref" not in str(alts[i]) else alts[i].get("$ref", str(alts[i])) for i in real}
                out["null"] |= nul
        t = n.get("type")
        if t:
            ts = {t} if isinstance(t, str) else set(t)
            out["null"] |= "null" in ts
            out["types"] = ts - {"null"} or None
        elif "properties" in n:
            out["types"] = {"object"}
        out["null"] |= n.get("nullable") is True
        for k in n.get("properties") or {}:
            out["props"][k] = at + ("properties", k)
        out["required"] |= {x for x in n.get("required") or [] if isinstance(x, str)} if isinstance(n.get("required"), list) else set()
        if "items" in n:
            out["items"] = at + ("items",)
        if isinstance(n.get("additionalProperties"), dict):
            out["extra"] = at + ("additionalProperties",)
        out["closed"] |= n.get("additionalProperties") is False
        out["enum"] = n.get("enum", [n["const"]] if "const" in n else out["enum"])
        out["format"] = n.get("format", out["format"])
        return out


class ApiDiff:
    METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

    def __init__(self, old, new, r):
        self.o, self.n, self.r = old, new, r

    def add(self, lv, name, msg, a=None, b=None):
        self.r.add(lv, name, msg, self.o.loc(a) if a is not None else None, self.n.loc(b) if b is not None else None)

    def openapi(self):
        key = lambda p: re.sub(r"\{[^}]*\}", "{}", p)
        A = {key(p): p for p in self.o.data.get("paths") or {}}
        B = {key(p): p for p in self.n.data.get("paths") or {}}
        base = lambda d: d.get("basePath") or [s.get("url") for s in d.get("servers") or [] if isinstance(s, dict)]
        if base(self.o.data) != base(self.n.data):
            self.add("check", self.o.path, f"server address changed from {base(self.o.data) or 'none'} to {base(self.n.data) or 'none'}", ("servers",), ("servers",))
        n = 0
        for k, p in A.items():
            at, item = self.o.follow(("paths", p))
            ops = [m for m in self.METHODS if m in (item or {})]
            n += len(ops)
            if k not in B:
                self.add("breaking", p, f"path removed ({', '.join(m.upper() for m in ops)})", at, ("paths",))
                continue
            bt, other = self.n.follow(("paths", B[k]))
            for m in ops:
                if m not in (other or {}):
                    self.add("breaking", f"{m.upper()} {p}", "method removed", at + (m,), bt)
                else:
                    self.operation(f"{m.upper()} {p}", at, bt, m)
            for m in self.METHODS:
                if m in (other or {}) and m not in ops:
                    self.add("added", f"{m.upper()} {p}", "new method", None, bt + (m,))
        for k, p in B.items():
            if k not in A:
                self.add("added", p, "new path", None, ("paths", p))
        self.r.counts["API operations"] = self.r.counts.get("API operations", 0) + n

    def params(self, doc, base, m):
        out, body = {}, None
        for at in (base, base + (m,)):
            _, node = doc.follow(at)
            for i, _ in enumerate((node or {}).get("parameters") or []):
                pa, p = doc.follow(at + ("parameters", i))
                if not isinstance(p, dict):
                    continue
                if p.get("in") == "body":
                    body = (pa, p)
                elif p.get("in") != "path":
                    out[(p.get("in"), str(p.get("name")).lower() if p.get("in") == "header" else p.get("name"))] = (pa, p)
        return out, body

    def operation(self, name, a, b, m):
        (P, pb), (Q, qb) = self.params(self.o, a, m), self.params(self.n, b, m)
        x, y = self.o.follow(a + (m,))[1], self.n.follow(b + (m,))[1]
        for k, (at, p) in P.items():
            if k not in Q:
                self.add("check", name, f"{k[0]} parameter '{k[1]}' removed; callers that send it may be ignored or rejected", at, b + (m,))
                continue
            bt, q = Q[k]
            if q.get("required") and not p.get("required"):
                self.add("breaking", name, f"{k[0]} parameter '{k[1]}' is now required", at, bt)
            self.schema(name, f"{k[0]} parameter '{k[1]}'", at + (("schema",) if "schema" in p else ()), bt + (("schema",) if "schema" in q else ()), "in")
        for k, (bt, q) in Q.items():
            if k not in P:
                self.add("breaking" if q.get("required") else "added", name, f"new {'required ' if q.get('required') else 'optional '}{k[0]} parameter '{k[1]}'", a + (m,) if q.get("required") else None, bt)
        ra, rx = self.o.follow(a + (m, "requestBody"))
        rb, ry = self.n.follow(b + (m, "requestBody"))
        if pb or qb:
            if pb and qb:
                self.schema(name, "request", pb[0] + ("schema",), qb[0] + ("schema",), "in")
            elif qb and qb[1].get("required"):
                self.add("breaking", name, "now needs a request body", a + (m,), qb[0])
        if ry and ry.get("required") and not (rx or {}).get("required"):
            self.add("breaking", name, "request body is now required", ra if rx else a + (m,), rb)
        if rx and ry:
            self.content(name, "request", ra, rx, rb, ry, "in")
        sa, sb = (d.get("security", w.data.get("security")) for d, w in ((x, self.o), (y, self.n)))
        if sb and {} not in sb and (not sa or {} in sa):
            self.add("breaking", name, "now needs authentication", a + (m,), b + (m, "security"))
        for code in (x.get("responses") or {}):
            at, bt = a + (m, "responses", code), b + (m, "responses", code)
            if code not in (y.get("responses") or {}):
                self.add("breaking" if code.startswith("2") else "check", name, f"response {code} removed", at, b + (m, "responses"))
                continue
            (at, p), (bt, q) = self.o.follow(at), self.n.follow(bt)
            if not isinstance(p, dict) or not isinstance(q, dict):
                continue
            if "schema" in p and "schema" in q:
                self.schema(name, f"response {code}", at + ("schema",), bt + ("schema",), "out")
            self.content(name, f"response {code}", at, p, bt, q, "out")

    def content(self, name, what, at, p, bt, q, way):
        for t in p.get("content") or {}:
            if t not in (q.get("content") or {}):
                self.add("breaking", name, f"{what} no longer {'accepts' if way == 'in' else 'offers'} {t}", at + ("content", t), bt)
            elif "schema" in p["content"][t] and "schema" in q["content"][t]:
                self.schema(name, what, at + ("content", t, "schema"), bt + ("content", t, "schema"), way)

    def schema(self, name, what, a, b, way, seen=(), field=""):
        """way: 'in' data callers send, 'out' data they receive, 'any' unknown."""
        x, y = self.o.schema(a), self.n.schema(b)
        if (x["at"], y["at"]) in seen or len(seen) > 40:
            return
        seen = seen + ((x["at"], y["at"]),)
        hard = "breaking" if way != "any" else "check"
        label = f"{what} field '{field}'" if field else what
        add = lambda lv, msg, p=x["at"], q=y["at"]: self.add(lv, name, msg, p, q)
        s, t = x["types"], y["types"]
        if s and t and s != t:
            wide = lambda ts: ts | ({"integer"} if "number" in ts else set())
            fine = s <= wide(t) if way == "in" else t <= wide(s) if way == "out" else False
            if not fine:
                add(hard, f"{label} changed type from {'/'.join(sorted(s))} to {'/'.join(sorted(t))}")
                return
        if x["null"] != y["null"]:
            if y["null"] and way == "out":
                add("check", f"{label} can now be null")
            elif x["null"] and way != "out":
                add(hard, f"{label} no longer accepts null")
        if x["enum"] is not None and y["enum"] is not None:
            lost, more = [v for v in x["enum"] if v not in y["enum"]], [v for v in y["enum"] if v not in x["enum"]]
            if lost and way != "out":
                add(hard, f"{label} no longer accepts {', '.join(map(str, lost))}")
            if more and way != "in":
                add("check", f"{label} can now be {', '.join(map(str, more))}; clients that list every value may fail")
        elif y["enum"] is not None and way != "out":
            add("check", f"{label} is now limited to {', '.join(map(str, y['enum'][:6]))}")
        if x["format"] and y["format"] and x["format"] != y["format"]:
            add("check", f"{label} changed format from {x['format']} to {y['format']}")
        if x["alts"] is not None and y["alts"] is not None and x["alts"] != y["alts"]:
            add("check", f"{label} has different alternatives (oneOf/anyOf)")
        if way != "out" and isinstance(x["node"], dict) and isinstance(y["node"], dict):
            for k, up in (("maxLength", 1), ("maximum", 1), ("maxItems", 1), ("minLength", -1), ("minimum", -1), ("minItems", -1)):
                p, q = x["node"].get(k), y["node"].get(k)
                if isinstance(q, (int, float)) and (q * up < p * up if isinstance(p, (int, float)) else q * up > 0 or up > 0):
                    add("check", f"{label} has a tighter {k}: {p if p is not None else 'none'} to {q}")
            if y["node"].get("pattern") and x["node"].get("pattern") != y["node"].get("pattern"):
                add("check", f"{label} has a new or changed pattern")
        dot = field + "." if field else ""
        for k, at in x["props"].items():
            f = f"{what} field '{dot}{k}'"
            if k not in y["props"]:
                lv = "breaking" if way == "out" or (way == "in" and y["closed"]) else "check"
                add(lv, f"{f} removed" + ("; callers that send it may be ignored or rejected" if lv == "check" and way == "in" else ""), at)
                continue
            if k in y["required"] and k not in x["required"] and way != "out":
                add(hard, f"{f} is now required", at, y["props"][k])
            if k in x["required"] and k not in y["required"] and way == "out":
                add("check", f"{f} may now be missing", at, y["props"][k])
            self.schema(name, what, at, y["props"][k], way, seen, dot + k)
        for k, bt in y["props"].items():
            if k not in x["props"]:
                need = k in y["required"] and way != "out"
                add(hard if need else "added", f"new {'required ' if need else ''}{what} field '{dot}{k}'", x["at"] if need else None, bt)
        for k in ("items", "extra"):
            if x[k] and y[k]:
                self.schema(name, what, x[k], y[k], way, seen, (field or "") + ("[]" if k == "items" else ".*"))

    def json_schema(self):
        self.r.counts["JSON Schema files"] = self.r.counts.get("JSON Schema files", 0) + 1
        self.schema(self.o.path, "schema", (), (), "any")


def json_kind(doc):
    d = doc.data
    if not isinstance(d, dict):
        return None
    if isinstance(d.get("paths"), dict) and ("openapi" in d or "swagger" in d):
        return "openapi"
    return "schema" if "json-schema.org" in str(d.get("$schema", "")) and ("properties" in d or "$ref" in d or "allOf" in d) else None


def json_diff(old, new, r, uses):
    def load(files, label):
        out = {}
        for p, raw in files.items():
            if not p.endswith(".json") or not uses(p) or p.endswith(("package.json", "package-lock.json")):
                continue
            if not re.search(rb'"(openapi|swagger|\$schema)"\s*:', raw):
                continue
            try:
                d = Doc(p, raw)
            except (ValueError, RecursionError) as e:
                r.unread.append(f"{p} ({label}): not valid JSON: {e}")
                continue
            if json_kind(d):
                out[p] = d
        return out
    A, B = load(old, "old"), load(new, "new")
    lost, fresh = [p for p in A if p not in B], [p for p in B if p not in A]
    for kind in ("openapi", "schema"):
        x, y = [p for p in lost if json_kind(A[p]) == kind], [p for p in fresh if json_kind(B[p]) == kind]
        if len(x) == len(y) == 1:
            B[x[0]] = B[y[0]]
        else:
            for p in x:
                if not any(u.startswith(p + " (new)") for u in r.unread):
                    r.add("check", p, "spec file removed, so its contents were not compared", f"{p}:1", f"{p} (gone)")
    for p, d in A.items():
        if p in B:
            t = ApiDiff(d, B[p], r)
            t.openapi() if json_kind(d) == "openapi" else t.json_schema()


# ---------------------------------------------------------------- packaging

def toml_value(s, i=0):
    """(value, end). Strings, lists and inline tables; anything else stays text."""
    space = re.compile(r"(?:\s|#[^\n]*(?:\n|$)|,)*")
    m = re.compile(r'''"""(.*?)"""|\'\'\'(.*?)\'\'\'|"((?:[^"\\\n]|\\.)*)"|'([^'\n]*)'(?:)''', re.S).match(s, i)
    if m:
        return next(g for g in m.groups() if g is not None), m.end()
    if s[i:i + 1] in ("[", "{"):
        end, out = "]" if s[i] == "[" else "}", [] if s[i] == "[" else {}
        i = space.match(s, i + 1).end()
        while i < len(s) and s[i] != end:
            k = None
            if end == "}":
                k = re.compile(r"""("[^"]+"|'[^']+'|[\w.-]+)\s*=\s*""").match(s, i)
                if not k:
                    return out, len(s)
                i = k.end()
            v, j = toml_value(s, i)
            if j <= i:
                return out, len(s)
            out.append(v) if k is None else out.update({k.group(1).strip("\"'"): v})
            i = space.match(s, j).end()
        return out, i + 1
    m = re.compile(r"[^,\]}\n#]*").match(s, i)
    v = m.group().strip()
    return {"true": True, "false": False}.get(v, v), m.end()


def mini_toml(text):
    """Enough TOML for packaging files, for Python before 3.11."""
    out, i = {}, 0
    cur = out
    line = re.compile(r"[^\n]*(\n|$)")
    keys = lambda t: [k.strip("\"'") for k in re.findall(r'"[^"]*"|\'[^\']*\'|[^.\s]+', t)]
    while i < len(text):
        m = re.compile(r"[ \t]*(\[\[)?\[?([^\[\]\n=]+)\][^\n]*(\n|$)").match(text, i)
        if m and text[i:m.end()].lstrip().startswith("["):
            cur = {} if m.group(1) else out
            for k in keys(m.group(2)):
                nxt = cur.setdefault(k, {})
                cur = nxt if isinstance(nxt, dict) else {}
            i = m.end()
            continue
        m = re.compile(r"""[ \t]*((?:"[^"\n]+"|'[^'\n]+'|[\w-]+)(?:\s*\.\s*(?:"[^"\n]+"|'[^'\n]+'|[\w-]+))*)[ \t]*=[ \t]*""").match(text, i)
        if m:
            v, i = toml_value(text, m.end())
            *up, k = keys(m.group(1))
            at = cur
            for u in up:
                nxt = at.setdefault(u, {})
                at = nxt if isinstance(nxt, dict) else {}
            at[k] = v
        i = line.match(text, i).end()
    return out


def dig(d, *keys):
    for k in keys:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def find_line(text, word, section=None):
    at = 0
    if section:
        m = re.search(r"^\s*\[" + re.escape(section) + r"\]", text, re.M)
        at = m.end() if m else 0
    m = re.compile(r"^\s*[\"']?" + re.escape(word) + r"[\"']?\s*[=:(]", re.M).search(text, at)
    return text.count("\n", 0, m.end()) + 1 if m else 1


def py_package(files, folder, r, label):
    """What installers see: scripts, extras, minimum Python, version. None when there is no packaging file."""
    out = {"scripts": {}, "extras": {}, "python": None, "version": None}
    found = False
    pre = folder + "/" if folder else ""
    raw = files.get(pre + "pyproject.toml")
    if raw is not None:
        text, p = raw.decode("utf-8", "replace"), pre + "pyproject.toml"
        try:
            d = tomllib.loads(text) if tomllib else mini_toml(text)
        except ValueError as e:
            r.unread.append(f"{p} ({label}): {e}")
            d = None
        if d and (d.get("project") or dig(d, "tool", "poetry")):
            found = True
            proj, poet = d.get("project") or {}, dig(d, "tool", "poetry") or {}
            for sec, t in (("project.scripts", proj.get("scripts")), ("project.gui-scripts", proj.get("gui-scripts")), ("tool.poetry.scripts", poet.get("scripts"))):
                for k in t or {}:
                    out["scripts"][k] = f"{p}:{find_line(text, k, sec)}"
            for sec, t in (("project.optional-dependencies", proj.get("optional-dependencies")), ("tool.poetry.extras", poet.get("extras"))):
                for k in t or {}:
                    out["extras"][k] = f"{p}:{find_line(text, k, sec)}"
            py = proj.get("requires-python") or dig(poet, "dependencies", "python")
            if isinstance(py, str):
                out["python"] = (py, f"{p}:{find_line(text, 'requires-python' if proj.get('requires-python') else 'python')}")
            v = proj.get("version") or poet.get("version")
            out["version"] = v if isinstance(v, str) else None
    raw = files.get(pre + "setup.cfg")
    if raw is not None:
        c, text, p = configparser.RawConfigParser(strict=False), raw.decode("utf-8", "replace"), pre + "setup.cfg"
        try:
            c.read_string(text)
        except configparser.Error:
            c = configparser.RawConfigParser()
        if c.has_section("metadata") or c.has_section("options"):
            found = True
            if c.has_option("options", "python_requires"):
                out["python"] = out["python"] or (c.get("options", "python_requires"), f"{p}:{find_line(text, 'python_requires')}")
            v = c.get("metadata", "version", fallback="")
            out["version"] = out["version"] or (v if v[:1].isdigit() else None)
            for line in c.get("options.entry_points", "console_scripts", fallback="").splitlines():
                if "=" in line:
                    k = line.split("=")[0].strip()
                    out["scripts"].setdefault(k, f"{p}:{find_line(text, k)}")
    raw = files.get(pre + "setup.py")
    if raw is not None:
        p = pre + "setup.py"
        try:
            call = next((x for x in ast.walk(ast.parse(raw)) if isinstance(x, ast.Call) and last(dotted(x.func)) == "setup"), None)
        except (SyntaxError, ValueError):
            call = None
        if call is not None:
            get = lambda k: literal(kwarg(call, k))[1] if kwarg(call, k) is not None else None
            if call.keywords:
                found = True
            if isinstance(get("python_requires"), str):
                out["python"] = out["python"] or (get("python_requires"), f"{p}:{kwarg(call, 'python_requires').lineno}")
            out["version"] = out["version"] or (get("version") if isinstance(get("version"), str) else None)
            ep = get("entry_points")
            for line in (ep.get("console_scripts") or []) if isinstance(ep, dict) else []:
                out["scripts"].setdefault(line.split("=")[0].strip(), f"{p}:{kwarg(call, 'entry_points').lineno}")
    return out if found else None


# Folders that setuptools itself skips when it looks for a package at the top of a project
NOT_FOUND = set("ci bin debian doc docs documentation manpages news newsfragments changelog test tests unit_test unit_tests example examples scripts tools "
                "util utils python build benchmark benchmarks exercise exercises htmlcov".split())
NOT_FOUND_FILE = set("setup conftest test tests example examples build toxfile noxfile pavement dodo tasks fabfile conanfile manage benchmark benchmarks exercise exercises".split())


class Project:
    """One packaging file: which Python files does an install contain? known is False when that can't be read."""
    def __init__(self, files, folder):
        self.folder, self.pre = folder, folder + "/" if folder else ""
        self.dirs, self.trees, self.one, self.known = set(), set(), set(), False
        self.here = [p[len(self.pre):] for p in files if p.startswith(self.pre) and p.endswith((".py", ".pyi"))]
        text = lambda n: files.get(self.pre + n, b"").decode("utf-8", "replace")
        try:
            d = tomllib.loads(text("pyproject.toml")) if tomllib else mini_toml(text("pyproject.toml"))
        except ValueError:
            d = {}
        cfg = configparser.RawConfigParser(strict=False)
        try:
            cfg.read_string(text("setup.cfg"))
        except configparser.Error:
            cfg = configparser.RawConfigParser(strict=False)
        try:
            call = next((x for x in ast.walk(ast.parse(files.get(self.pre + "setup.py", b""))) if isinstance(x, ast.Call) and last(dotted(x.func)) == "setup"), None)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            call = None
        proj, poet = dig(d, "project") or {}, dig(d, "tool", "poetry") or {}
        self.real = bool(proj or poet or cfg.has_section("metadata") or cfg.has_section("options") or call)
        says = proj.get("classifiers") or poet.get("classifiers") or []
        self.name = str(proj.get("name") or poet.get("name") or cfg.get("metadata", "name", fallback="") or literal(kwarg(call, "name"))[1] or folder or "the project")
        self.private = any(str(c).startswith("Private ::") for c in says) or dig(d, "tool", "uv", "package") is False or poet.get("package-mode") is False
        if self.real:
            self.known = bool(self.read(d, proj, poet, cfg, call)) and any(self.has(p) for p in self.here)

    def tree(self, *places):
        """Take whole folders or single modules that exist, given as paths without .py."""
        for p in places:
            p = os.path.normpath(p).replace(os.sep, "/")
            if p == "." or any(x.startswith(p + "/") for x in self.here):
                self.trees.add("" if p == "." else p + "/")
            elif {p, p + ".py", p + ".pyi"} & set(self.here):
                self.one |= {p, p + ".py", p + ".pyi"}
        return bool(self.trees or self.one)

    def find(self, where=".", include=("*",), exclude=(), spaces=True):
        """What setuptools.find_packages() finds, or find_namespace_packages() with spaces."""
        where = "" if where in (".", "") else where.strip("/") + "/"
        folders = {str(q) for p in self.here if p.startswith(where) for q in list(PurePosixPath(p[len(where):]).parents)[:-1]}
        for f in folders:
            up = [f, *map(str, list(PurePosixPath(f).parents)[:-1])]
            name = f.replace("/", ".")
            if (spaces or all(where + u + "/__init__.py" in self.here for u in up)) and any(fnmatch.fnmatchcase(name, x) for x in include) and not any(fnmatch.fnmatchcase(name, x) for x in exclude):
                self.dirs.add(where + f)
        return True

    def listed(self, packages, modules, where):
        """packages and py_modules written out by name, with package_dir."""
        def place(name):
            for i in range(name.count(".") + 1, 0, -1):
                head = ".".join(name.split(".")[:i])
                if head in where:
                    return "/".join([where[head].strip("/"), *name.split(".")[i:]])
            return os.path.normpath(os.path.join(where.get("", ""), name.replace(".", "/")))
        self.dirs |= {place(x) for x in packages}
        for m in modules:
            self.one |= {place(m) + ".py", place(m) + ".pyi"}
        return True

    def read(self, d, proj, poet, cfg, call):
        words = lambda v: [x for x in re.split(r"[\s,]+", v or "") if x]
        strs = lambda v: [x for x in v if isinstance(x, str)] if isinstance(v, (list, tuple)) else [v] if isinstance(v, str) else []
        tool, back = dig(d, "tool") or {}, str(dig(d, "build-system", "build-backend") or "")
        name = re.sub(r"[-.]+", "_", self.name)
        names = [x for n in dict.fromkeys((name, name.lower())) for x in ("src/" + n, n)]
        if "poetry" in back or poet and not back:
            got = [x for x in poet.get("packages") or [] if isinstance(x, dict) and x.get("include")]
            return self.tree(*[os.path.join(x.get("from") or "", x["include"].split("*")[0].rstrip("/") or ".") for x in got] or names)
        if "hatch" in back:
            for t in (dig(tool, "hatch", "build", "targets", "wheel") or {}, dig(tool, "hatch", "build") or {}):
                got = strs(t.get("packages")) or strs(t.get("only-include")) or strs(t.get("include"))
                if got:
                    return self.tree(*[x.split("*")[0].strip("/") or "." for x in got])
            return self.tree(*names)
        if "flit" in back:
            n = (dig(tool, "flit", "module", "name") or dig(tool, "flit", "metadata", "module") or name).replace(".", "/")
            return self.tree("src/" + n, n)
        if back.startswith("uv"):
            t = dig(tool, "uv", "build-backend") or {}
            return self.tree(*[os.path.join(t.get("module-root", "src"), n.replace(".", "/")) for n in strs(t.get("module-name")) or [name, name.lower()]])
        if "maturin" in back:
            top = dig(tool, "maturin", "python-source") or "."
            return self.tree(*[os.path.join(top, n) for n in (name, name.lower())])
        if back and "setuptools" not in back:
            return self.tree(*names)

        st = tool.get("setuptools") or {}
        where = {k: v for k, v in (st.get("package-dir") or {}).items() if isinstance(v, str)}
        packages, modules = st.get("packages"), strs(st.get("py-modules"))
        self.one |= set(strs(st.get("script-files")))
        stated = "packages" in st or "py-modules" in st
        if isinstance(packages, dict):
            f = packages.get("find")
            f = f if isinstance(f, dict) else {}
            for w in strs(f.get("where")) or ["."]:
                self.find(w, strs(f.get("include")) or ["*"], strs(f.get("exclude")), f.get("namespaces", True))
            packages = []
        elif packages is None and cfg.has_section("options"):
            o = lambda k, sec="options": cfg.get(sec, k, fallback="")
            where = where or {k.strip(): v.strip() for k, _, v in (x.partition("=") for x in re.split(r"[\n,]", o("package_dir"))) if v.strip()}
            raw = o("packages").strip()
            modules = modules or words(o("py_modules"))
            stated = stated or bool(raw or modules)
            if raw in ("find:", "find_namespace:"):
                sec = "options.packages.find"
                self.find(o("where", sec) or ".", words(o("include", sec)) or ["*"], words(o("exclude", sec)), raw != "find:")
            else:
                packages = words(raw)
        if call is not None and not stated:
            if any(k.arg is None for k in call.keywords):
                return False
            ok, v = literal(kwarg(call, "package_dir")) if kwarg(call, "package_dir") is not None else (True, {})
            if not ok or not isinstance(v, dict):
                return False
            where = where or v
            p, m, s = kwarg(call, "packages"), kwarg(call, "py_modules"), kwarg(call, "scripts")
            self.one |= set(strs(literal(s)[1])) if s is not None else set()
            stated = p is not None or m is not None
            if m is not None:
                if not literal(m)[0]:
                    return False
                modules = strs(literal(m)[1])
            if isinstance(p, ast.Call) and last(dotted(p)) in ("find_packages", "find_namespace_packages"):
                given = dict(zip(("where", "exclude", "include"), p.args), **{k.arg: k.value for k in p.keywords if k.arg})
                if not all(literal(x)[0] for x in given.values()):
                    return False
                given = {k: literal(x)[1] for k, x in given.items()}
                self.find(given.get("where", "."), strs(given.get("include")) or ["*"], strs(given.get("exclude")), "namespace" in last(dotted(p)))
            elif p is not None:
                if not literal(p)[0]:
                    return False
                packages = strs(literal(p)[1])
        if stated:
            return self.listed(strs(packages), modules, where)
        if where and set(where) != {""}:
            return False
        if where or any(p.startswith("src/") for p in self.here):
            return self.tree(where.get("", "src"))
        if not (back or st or call or dig(d, "build-system")):
            return False  # it may be an application that is never installed
        tops = {p.split("/")[0] for p in self.here if "/" in p} - NOT_FOUND
        tops = {t for t in tops if t.isidentifier() and t[0] != "_"}
        if not tops:
            tops = {p.rsplit(".", 1)[0] for p in self.here if "/" not in p and p[0] != "_"} - NOT_FOUND_FILE
        return len(tops) == 1 and self.tree(*tops)  # with several, setuptools refuses to guess

    def has(self, path):
        return path in self.one or path.rpartition("/")[0] in self.dirs and "/" in path or any(path.startswith(t) for t in self.trees)


class Installed:
    """Which files reach users: those in the packages that the project publishes. The package at the top of
    the repository decides; others inside it have their own version. Unsure means counted."""
    def __init__(self, files, named):
        names = ("pyproject.toml", "setup.cfg", "setup.py")
        folders = {p.rpartition("/")[0] for p in files if p.rsplit("/", 1)[-1] in names}
        found = [] if named else [q for q in (Project(files, f) for f in sorted(folders, key=lambda f: (f.count("/") + bool(f), f))) if q.real]
        self.all, self.main, self.memo = found, [], {}
        for q in found:
            if not q.private and not any(q.pre.startswith(m.pre) for m in self.main):
                self.main.append(q)

    def why(self, path):
        """"" when users get this file, else the reason they don't."""
        if path not in self.memo:
            self.memo[path] = self._why(path)
        return self.memo[path]

    def counts(self, path):
        return not self.why(path)

    def _why(self, path):
        inside = [q for q in self.all if path.startswith(q.pre)]
        if not self.main or not inside:
            return ""
        owner = max(inside, key=lambda q: len(q.pre))
        if path.rsplit("/", 1)[-1] not in ("pyproject.toml", "setup.cfg", "setup.py"):
            for q in self.main:
                if q in inside and (q.has(path[len(q.pre):]) if q.known else q is owner):
                    return ""
        elif owner in self.main:
            return ""
        if owner in self.main:
            return f"not installed with {owner.name}"
        return f"part of {owner.name}, " + ("which is not published" if owner.private else "a separate package")


DOC_SKIP = re.compile(r"(^|/)(\.[^/]+/|(changelog|changes|history|news|release|license|contributing|agents|claude|code_of_conduct|security|authors)[^/]*$)", re.I)


def is_doc(path):
    if DOC_SKIP.search(path) or set(path.split("/")[:-1]) & (NEVER | {"tests", "test", "fixtures"}):
        return False
    return path.endswith((".md", ".rst", ".adoc")) or bool({"examples", "example", "docs", "doc"} & set(path.split("/")[:-1])) and path.endswith((".py", ".ipynb", ".txt"))


def minimum(spec):
    v = [tuple(int(x) for x in m.split(".")[:2]) for m in re.findall(r"(?:>=|\^|~=|~|==|>)\s*v?(\d+(?:\.\d+)?)", spec)]
    v = [x if len(x) == 2 else x + (0,) for x in v]
    return max(v) if v else None


def packaging_diff(old, new, r):
    folders = lambda fs, names: {p.rsplit("/", 1)[0] if "/" in p else "" for p in fs if p.rsplit("/", 1)[-1] in names}
    versions = []
    names = ("pyproject.toml", "setup.cfg", "setup.py")
    for d in sorted(folders(old, names)):
        a = py_package(old, d, r, "old")
        if not a:
            continue
        b = py_package(new, d, r, "new")
        label = d or "package"
        if not b:
            if not any(u.split(" ")[0].rsplit("/", 1)[0] == d or "/" not in u.split(" ")[0] and not d for u in r.unread):
                r.add("check", label, "Python packaging file removed or moved; scripts and Python version were not compared", f"{d + '/' if d else ''}{next(n for n in names if (d + '/' if d else '') + n in old)}:1", None)
            continue
        versions.append((d, a["version"], b["version"]))
        r.counts["packages"] = r.counts.get("packages", 0) + 1
        home = next((x for x in [*b["scripts"].values(), (b["python"] or ("", ""))[1]] if x), "").rsplit(":", 1)[0] or f"{d + '/' if d else ''}pyproject.toml"
        for k, loc in a["scripts"].items():
            if k not in b["scripts"]:
                r.add("breaking", label, f"installed command '{k}' removed", loc, f"{home} (no longer there)")
        for k, loc in b["scripts"].items():
            if k not in a["scripts"]:
                r.add("added", label, f"new installed command '{k}'", None, loc)
        for k, loc in a["extras"].items():
            if k not in b["extras"]:
                r.add("check", label, f"optional extra '{k}' removed; installing it only prints a warning, then its dependencies are missing", loc, f"{home} (no longer there)")
        if b["python"]:
            lo, hi = minimum((a["python"] or ("",))[0]), minimum(b["python"][0])
            locs = ((a["python"] or (0, None))[1], b["python"][1])
            if hi and lo and hi > lo:
                r.add("breaking", label, f"minimum Python raised from {'.'.join(map(str, lo))} to {'.'.join(map(str, hi))}", *locs)
            elif hi and lo and hi < lo:
                r.add("added", label, f"minimum Python lowered from {'.'.join(map(str, lo))} to {'.'.join(map(str, hi))}", *locs)
            elif hi and not lo:
                r.add("check", label, f"now needs Python {b['python'][0]}; no minimum was stated before", *locs)
    for p in sorted(x for x in old if x.rsplit("/", 1)[-1] == "package.json"):
        try:
            a = Doc(p, old[p])
            b = Doc(p, new[p]) if p in new else None
        except (ValueError, RecursionError) as e:
            r.unread.append(f"{p}: not valid JSON: {e}")
            continue
        if not isinstance(a.data, dict) or b and not isinstance(b.data, dict):
            continue
        if b is None:
            r.add("check", p, "package removed or moved, so its exports were not compared", f"{p}:1", f"{p} (gone)")
            continue
        versions.append((p.rpartition("/")[0], a.data.get("version"), b.data.get("version")))
        r.counts["packages"] = r.counts.get("packages", 0) + 1
        npm(a, b, r, a.data.get("name") or p)
    return versions


def exports_of(d):
    """{subpath: {condition: target}}"""
    e, out = d.get("exports"), {}

    def leaf(x, cond):
        if isinstance(x, str):
            return {cond or "default": x}
        if isinstance(x, list):
            return leaf(x[0], cond) if x else {}
        got = {}
        for k, v in (x or {}).items():
            got.update(leaf(v, k if k != "default" or not cond else cond))
        return got
    if e is None:
        return None
    if isinstance(e, dict) and any(k.startswith(".") for k in e):
        for k, v in e.items():
            out[k] = leaf(v, "")
    else:
        out["."] = leaf(e, "")
    return {k: v for k, v in out.items() if v}


def npm(a, b, r, name):
    x, y = a.data, b.data
    add = lambda lv, msg, p, q: r.add(lv, name, msg, a.loc(p), b.loc(q))
    if x.get("name") != y.get("name") and x.get("name"):
        add("breaking", f"package renamed to {y.get('name')}", ("name",), ("name",))
    bins = lambda d: d.get("bin") if isinstance(d.get("bin"), dict) else {str(d.get("name", "")).split("/")[-1]: d["bin"]} if d.get("bin") else {}
    for k in bins(x):
        if k not in bins(y):
            add("breaking", f"installed command '{k}' removed", ("bin", k), ("bin",))
    for k in bins(y):
        if k not in bins(x):
            r.add("added", name, f"new installed command '{k}'", None, b.loc(("bin", k)))
    e, f = exports_of(x), exports_of(y)
    match = lambda k, t: k in t or any("*" in p and re.fullmatch(re.escape(p).replace(r"\*", ".+"), k) for p in t)
    if e is None and f is not None:
        add("check", "'exports' added; imports of files inside the package that it does not list now fail", (), ("exports",))
        if "." not in f and (x.get("main") or x.get("module")):
            add("breaking", "'exports' has no '.' entry, so importing the package itself fails", ("main",), ("exports",))
    elif e is not None and f is None:
        extra = [k for k in e if k != "."]
        if extra:
            add("check", f"'exports' removed; confirm {', '.join(extra[:5])} still point to real files", ("exports",), ())
    elif e is not None:
        for k, conds in e.items():
            if not match(k, f):
                add("breaking", f"export '{k}' removed", ("exports", k), ("exports",))
            elif k in f:
                for c in conds:
                    if c not in f[k] and "default" not in f[k] and c in ("import", "require", "node", "browser", "default"):
                        add("breaking", f"export '{k}' no longer supports '{c}'", ("exports", k, c), ("exports", k))
                    elif c == "types" and c not in f[k]:
                        add("check", f"export '{k}' no longer lists its types", ("exports", k, c), ("exports", k))
        for k in f:
            if not match(k, e):
                r.add("added", name, f"new export '{k}'", None, b.loc(("exports", k)))
    if f is None:
        norm = lambda v: re.sub(r"^\./", "", v or "index.js")
        if norm(x.get("main")) != norm(y.get("main")) and (x.get("main") or y.get("main")):
            add("check", f"'main' changed from {x.get('main') or 'index.js'} to {y.get('main') or 'index.js'}; confirm it exports the same things", ("main",), ("main",))
    if (x.get("type") or "commonjs") != (y.get("type") or "commonjs"):
        add("check", f"module type changed from {x.get('type') or 'commonjs'} to {y.get('type') or 'commonjs'}; require() or import of .js files may fail", ("type",), ("type",))
    n, m = (minimum(str(dig(d, "engines", "node") or "").replace(".x", "")) for d in (x, y))
    if n and m and m > n:
        add("breaking", f"minimum Node raised from {dig(x, 'engines', 'node')} to {dig(y, 'engines', 'node')}", ("engines", "node"), ("engines", "node"))


# ---------------------------------------------------------------- .d.ts, approximate

def blank_ts(text):
    keep = lambda m: m.group() if m.group()[0] in "\"'`" else re.sub(r"[^\n]", " ", m.group())
    return re.sub(r"\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`|/\*.*?\*/|//[^\n]*", keep, text, flags=re.S)


def ts_end(text, at):
    depth = 0
    for i in range(at, len(text)):
        c = text[i]
        if c in "{([":
            depth += 1
        elif c in "})]":
            depth -= 1
            if depth <= 0 and c == "}" and not re.match(r"\s*[|&;,)\]>[]", text[i + 1:i + 40]):
                return i + 1
        elif c == ";" and depth <= 0:
            return i
    return len(text)


class Dts:
    DECL = re.compile(r"\bexport\s+(?:declare\s+)?(default\s+)?(?:abstract\s+)?(?:async\s+)?(function|class|interface|type|const\s+enum|const|let|var|enum|namespace|module)\s+([\w$]+)")

    def __init__(self, files):
        self.files = {p: blank_ts(b.decode("utf-8", "replace")) for p, b in files.items()}
        self.cache = {}

    def names(self, p):
        """({name: (line, text)}, True if some exports could not be followed)"""
        if p in self.cache:
            return self.cache[p]
        text = self.files[p]
        out, vague = {}, False
        self.cache[p] = (out, vague)
        line = lambda i: text.count("\n", 0, i) + 1
        for m in self.DECL.finditer(text):
            n = "default" if m.group(1) else m.group(3)
            body = re.sub(r"\s+", " ", text[m.start():ts_end(text, m.end())]).strip()
            old = out.get(n)
            out[n] = (old[0], old[1] + " " + body) if old else (line(m.start()), body)
        for m in re.finditer(r"\bexport\s+(?:type\s+)?\{([^}]*)\}", text):
            for part in m.group(1).split(","):
                w = part.replace("type ", " ").split()
                if w:
                    out.setdefault(w[-1], (line(m.start()), ""))
        for m in re.finditer(r"\bexport\s+(default\b(?!\s+(?:abstract\s+)?(?:function|class|interface)\s+\w)|=)", text):
            out.setdefault("default" if m.group(1) != "=" else "export =", (line(m.start()), ""))
        for m in re.finditer(r"\bexport\s+\*\s*(?:as\s+([\w$]+)\s+)?from\s*[\"']([^\"']+)[\"']", text):
            if m.group(1):
                out.setdefault(m.group(1), (line(m.start()), ""))
                continue
            base = os.path.normpath(os.path.join(os.path.dirname(p), re.sub(r"\.[cm]?js$", "", m.group(2)))) if m.group(2).startswith(".") else None
            t = next((c for c in (f"{base}.d.ts", f"{base}/index.d.ts") if c in self.files), None) if base else None
            if t is None:
                vague = True
                continue
            more, v = self.names(t)
            vague = vague or v
            for k, val in more.items():
                if k != "default":
                    out.setdefault(k, val if val[1] else (line(m.start()), ""))
        self.cache[p] = (out, vague)
        return self.cache[p]


def members(body):
    if "{" not in body:
        return set()
    inner, depth, buf, out = body[body.index("{") + 1:], 0, "", []
    for c in inner:
        depth += c in "{([<"
        depth -= c in "})]>"
        if c in ";," and depth <= 0:
            out.append(buf)
            buf = ""
        else:
            buf += c
    return {m.group(1) for m in (re.match(r"\s*(?:(?:readonly|static|get|set|abstract|protected|public)\s+)*([\w$]+)\??\s*[:(<=]?", x) for x in out + [buf]) if m}


def dts_diff(old, new, r):
    pick = lambda fs: {p: b for p, b in fs.items() if p.endswith(".d.ts")}
    a, b = Dts(pick(old)), Dts(pick(new))
    if not a.files:
        return
    entries = set()
    for p, raw in old.items():
        if p.rsplit("/", 1)[-1] == "package.json":
            try:
                d = json.loads(raw)
                for t in (d.get("types"), d.get("typings")):
                    if t:
                        entries.add(os.path.normpath(os.path.join(os.path.dirname(p), t)))
            except (ValueError, AttributeError):
                pass
    entries = {e for e in entries if e in a.files} or {p for p in a.files if p.endswith("index.d.ts")}
    count = 0
    for p in a.files:
        x, _ = a.names(p)
        count += len(x)
        y, vague = b.names(p) if p in b.files else ({}, False)
        inner = bool(entries) and p not in entries
        if p not in b.files:
            r.add("check" if inner else "breaking", p, "[approximate] type file removed", f"{p}:1", f"{p} (gone)")
            continue
        for n, (line, body) in x.items():
            if n not in y:
                lv = "check" if inner or vague else "breaking"
                r.add(lv, f"{p} {n}", "[approximate] export removed" + ("; this is not the package's main type file" if inner else "; some exports could not be followed" if vague else ""), f"{p}:{line}", f"{p} (no longer there)")
            elif body and y[n][1] and re.sub(r"[\s;,]", "", body) != re.sub(r"[\s;,]", "", y[n][1]):
                lost = sorted(members(body) - members(y[n][1]))
                r.add("check", f"{p} {n}", "[approximate] declaration changed" + (f"; no longer has {', '.join(lost[:5])}" if lost else ""), f"{p}:{line}", f"{p}:{y[n][0]}")
        for n, (line, _) in y.items():
            if n not in x:
                r.add("added", f"{p} {n}", "[approximate] new export", None, f"{p}:{line}")
    r.counts["TypeScript exports (approximate)"] = count


# ---------------------------------------------------------------- report

def bump(versions, has_breaking, has_check, has_added, soft=False):
    if soft:  # only undocumented names broke, so it depends on what the project promises
        strict = bump([v[:2] + (None,) for v in versions], True, False, False)
        mild = bump([v[:2] + (None,) for v in versions], False, False, has_added)
        said = next((v[2] for v in versions if v[2] and v[2] != v[1]), None)
        return (f"{mild} if undocumented names are private in this project, or {strict} if they are not"
                + (f". The new version says {said}" if said else ""))
    kind = "major" if has_breaking else "minor" if has_added else "patch"
    top = min(versions, key=lambda v: v[0].count("/") + bool(v[0]), default=None)
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", str(top[1])) if top and top[1] else None
    tail = "; it would be major if any CHECK THIS item turns out to break callers" if has_check and not has_breaking else ""
    if not m:
        return f"{kind} version bump{tail}"
    x, y, z = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if x == 0:
        want = (0, y + 1, 0) if has_breaking else (0, y, z + 1)
        text = f"{'minor' if has_breaking else 'patch'} version bump, {top[1]} to {'.'.join(map(str, want))} (before 1.0, a minor bump signals a break)"
    else:
        want = {"major": (x + 1, 0, 0), "minor": (x, y + 1, 0), "patch": (x, y, z + 1)}[kind]
        text = f"{kind} version bump, {top[1]} to {'.'.join(map(str, want))}"
    m = re.match(r"v?(\d+)\.(\d+)(?:\.(\d+))?", str(top[2])) if top[2] and top[2] != top[1] else None
    if m:
        got = tuple(int(v or 0) for v in m.groups())
        text += f". The new version says {top[2]}, which is {'enough' if got >= want else 'too small'}"
    return text + tail


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", help="only compare these files or folders (default: the whole repo, without tests, docs, examples and vendored code)")
    ap.add_argument("--old", required=True, metavar="REF", help="git ref callers use today, such as the last release tag or main")
    ap.add_argument("--new", default="working", metavar="REF", help="git ref to check, or 'working' for the current files (default)")
    ap.add_argument("--merge-base", action="store_true", help="compare with the point where the new version branched off, not the tip of --old")
    ap.add_argument("--expect", action="append", default=[], metavar="REGEX", help="a breaking change the user has accepted, matched on 'name: message'; still counts for the version bump")
    ap.add_argument("--strict", action="store_true", help="exit 1 for CHECK THIS items too")
    ap.add_argument("--show", type=int, default=15, help="how many ADDED items to print (default 15)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON")
    a = ap.parse_args()
    if a.old.startswith("-") or a.new.startswith("-"):
        fail("--old and --new can't start with a dash")
    try:
        expect = [re.compile(e) for e in a.expect]
    except re.error as e:
        fail(f"bad --expect pattern: {e}")
    top = git("rev-parse", "--show-toplevel", ok=True)
    if top.returncode:
        fail("not inside a git repository")
    root = Path(os.fsdecode(top.stdout.rstrip(b"\n")))
    roots = []
    for p in a.paths:
        try:
            roots.append(Path(os.path.abspath(p)).resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            fail(f"{p} is outside the repository")
    os.chdir(root)
    r = Report()
    old, new = commit(a.old), None if a.new == "working" else commit(a.new)
    base = git("merge-base", old, new or "HEAD", ok=True).stdout.decode().strip()
    if a.merge_base:
        if not base:
            fail("the two versions share no history, so there is no merge base")
        old = base
    elif base and base != old:
        n = git("rev-list", "--count", f"{base}..{old}").stdout.decode().strip()
        r.note(f"{a.old} has {n} commit(s) the new version does not; things added there look removed. Use --merge-base to check only this branch's changes")
    changed = names_of(git("diff", "--name-only", "--no-renames", "-z", old, *([new] if new else [])).stdout)
    if new is None:
        changed += names_of(git("ls-files", "-o", "--exclude-standard", "-z").stdout)
    scope = [p for p in changed if not roots or any(x == "." or p == x or p.startswith(x + "/") for x in roots)]
    if not scope:
        fail(f"no files differ between {a.old} and {a.new}" + (" in the paths given" if roots else "") + ", so nothing was compared")

    uses = lambda p: wanted(p, roots)
    A, B = read_side(old, roots, root), read_side(new, roots, root)
    pa = Python(A, uses, r, "old")
    pb = Python(B, uses, r, "new", pa.names)
    named = any(x != "." for x in roots)  # what the user names counts
    old_in, new_in = Installed(A, named), Installed(B, named)
    diff = PyDiff(pa, pb, r, old_in, new_in)
    r.part = "python"
    diff.run()
    r.part = "command"
    cli_diff(pa, pb, r)
    r.part = "spec"
    json_diff(A, B, r, uses)
    r.part = "packaging"
    versions = packaging_diff(A, B, r)
    r.part = "types"
    dts_diff(A, B, r)

    other = {}
    for p in scope:
        ext = PurePosixPath(p).suffix
        if uses(p) and not p.endswith(".d.ts") and ext in OTHER_CODE:
            other[ext] = other.get(ext, 0) + 1
        elif uses(p) and ext in (".yaml", ".yml") and re.search(r"openapi|swagger", p, re.I):
            r.unread.append(f"{p}: YAML specs are not read; convert both versions to JSON to compare them")
    if other:
        r.note("changed but not compared: " + ", ".join(f"{n} {e} file(s)" for e, n in sorted(other.items())))
    counts = {k: v for k, v in r.counts.items() if v}
    if not counts and not r.items:
        fail(("nothing could be compared" if r.unread else "found no public interface this script can read in the old version") + (f" ({'; '.join(r.unread + r.notes)})" if r.unread or r.notes else ""))
    compared = [p for p in scope if p in A or p in B]

    for f in r.items:
        f["expected"] = f["level"] == "breaking" and any(e.search(f"{f['name']}: {f['message']}") for e in expect)
    known = diff.documented(lambda: "\n".join(x.decode("utf-8", "replace") for x in read_side(old, roots, root, is_doc).values()))
    for f in r.items:
        part, names = f.pop("part"), [f["name"], *f["also"]]
        py, inside, loc = (pa, old_in, f["old"]) if f["old"] else (pb, new_in, f["new"])
        path = re.sub(r"( \(.*\)|:\d+)$", "", loc or "")
        homes = [m.path for m in (module_of(py, n) for n in names) if m] if part == "python" else [path] if part in ("command", "packaging") else []
        reasons = [inside.why(p) for p in homes or [""]]
        f["scope"] = "internal" if homes and all(reasons) else "public"
        if f["scope"] == "internal":
            f["why"] = reasons[0]
        elif part == "python" and f["level"] == "breaking" and not any(known(n) for n in names):
            f["scope"] = "undocumented"
    inner = [f for f in r.items if f["scope"] == "internal"]
    by = lambda lv: [f for f in r.items if f["level"] == lv and not f["expected"] and f["scope"] != "internal"]
    bad, look, more, meant = by("breaking"), by("check"), by("added"), [f for f in r.items if f["expected"] and f["scope"] != "internal"]
    soft = bool(bad or meant) and all(f["scope"] == "undocumented" for f in bad + meant)
    versions = [v for v in versions if old_in.counts((v[0] + "/" if v[0] else "") + "pyproject.toml")] or versions
    advice = bump(versions, bool(bad or meant), bool(look), bool(more), soft)
    blind = bool(r.unread) or (bool(other) and not compared)
    code = 1 if bad or (a.strict and look) else 2 if blind else 0
    verdict = ("BREAKING CHANGES FOUND" + ", ONLY IN UNDOCUMENTED NAMES" * soft if bad else "COULD NOT FULLY CHECK" if blind else "ONLY ACCEPTED BREAKING CHANGES" if meant else "NO BREAKING CHANGE FOUND")
    if a.json:
        print(json.dumps({"verdict": verdict, "old": a.old, "new": a.new, "compared": counts, "findings": r.items, "suggested": advice, "unread": r.unread, "notes": r.notes}, indent=1))
        sys.exit(code)

    for title, items in (("BREAKING", bad), ("BREAKING, ACCEPTED", meant), ("CHECK THIS", look), ("ADDED", more)):
        if not items:
            continue
        print(f"{title} ({len(items)})")
        for f in items[:a.show] if title == "ADDED" else items:
            also = f" (+{len(f['also'])} more: {', '.join(f['also'][:3])})" if f["also"] else ""
            print(f"  {f['name']}: {f['message']}{also}" + " [undocumented]" * (f["scope"] == "undocumented"))
            if title != "ADDED":
                print(f"      old {f['old'] or '-'}   new {f['new'] or '-'}")
            else:
                print(f"      {f['new'] or f['old']}")
        if title == "ADDED" and len(items) > a.show:
            print(f"  ... and {len(items) - a.show} more (use --show)")
        print()
    if inner:
        told = [f for f in inner if f["level"] != "added"]
        print(f"INTERNAL, NOT COUNTED ({len(inner)}): not part of what the project installs")
        for f in told:
            print(f"  {f['name']}: {f['message']} [{LEVELS[f['level']]}; {f['why']}]")
            print(f"      old {f['old'] or '-'}   new {f['new'] or '-'}")
        if len(told) < len(inner):
            print(f"  {'and ' * bool(told)}{len(inner) - len(told)} added")
        apart = sorted({q.folder for f in told for q in old_in.all if q not in old_in.main and f["old"] and f["old"].startswith(q.pre) and not q.private})
        if apart:
            print(f"  To judge a separate package by itself, name its folder: {', '.join(apart[:5])}")
        print()
    if not r.unread and not any("not compared" in n for n in r.notes):
        print("not read: none")
    for u in r.unread:
        print(f"! not read: {u}")
    for n in r.notes:
        print(f"! {n}")
    print(f"{verdict}: {len(bad)} breaking, {len(look)} to check, {len(more)} added" + (f", {len(meant)} accepted" if meant else "") + (f", {len(inner)} internal" if inner else "") + f", {a.old} to {a.new}")
    print("compared " + (", ".join(f"{v} {k}" for k, v in counts.items()) or "nothing from the old version"))
    if soft:
        print("Every breaking item is a name found in no __all__, not in the top-level package and not in the docs here. Callers who import it directly still break.")
    if not blind or bad:
        print(f"suggested: {advice}")
    print("Signatures only. Changed results, errors and output formats are not visible here.")
    sys.exit(code)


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
    except Exception as e:  # a crash must not look like exit 1, "problem found"
        fail(f"this script failed: {type(e).__name__}: {e}")
