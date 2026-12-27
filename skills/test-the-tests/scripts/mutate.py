#!/usr/bin/env python3
"""Break the code on purpose and see whether the tests notice. Standard library only."""
import argparse
import ast
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue

STATE = Path(".nobluff/mutants.json")
CMP = {ast.Lt: ("<", "<="), ast.LtE: ("<=", "<"), ast.Gt: (">", ">="), ast.GtE: (">=", ">"), ast.Eq: ("==", "!="),
       ast.NotEq: ("!=", "=="), ast.In: ("in", "not in"), ast.Is: ("is", "is not")}
BIN = {ast.Add: ("+", "-"), ast.Sub: ("-", "+"), ast.Mult: ("*", "/"), ast.Div: ("/", "*"),
       ast.FloorDiv: ("//", "/"), ast.Mod: ("%", "*")}
JS, TS = {".js", ".mjs", ".cjs", ".jsx"}, {".ts", ".mts", ".cts", ".tsx"}
C_LIKE = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".cs"}
GENERIC = {".java", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".h", ".cs", ".kt", ".swift", ".rs", ".scala", ".dart"}
HASH = {".rb", ".php"}
ROOT = Path.cwd().resolve()
KNOWN = JS | TS | C_LIKE | GENERIC | HASH | {".go"}


def fail(m):
    print(f"error: {m}", file=sys.stderr)
    sys.exit(2)


HEAD = re.compile(r"""^\s*(?:(?:export|default|public|private|protected|internal|static|async|final|override|abstract|synchronized|pub(?:\([^)]*\))?|get|set|local|virtual|inline)\s+)*
    (?:(?:function\s*\*?|def|fn|fun|func(?:\s*\([^)]*\))?)\s+(?P<a>[\w$.]+[?!]?)|(?:const|let|var)\s+(?P<b>[\w$]+)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:function\b|\(|[\w$]+\s*=>|<)
    |(?:class|struct|impl|interface|module|object)\s+(?P<c>[\w$.:]+)|(?:[\w$<>\[\],.?*&:]+\s+)*[*&]?(?P<d>[#\w$]+)\s*(?:=\s*(?:async\s*)?\(.*=>|\([^;]*$|\(.*\{\s*$|\(.*\{.*\}\s*$))""", re.X)
NOT_A_NAME = {"if", "for", "while", "switch", "catch", "return", "else", "do", "try", "with", "elif", "match", "await", "throw", "new", "typeof", "super", "constructor("}


def python_places(src):
    """[(first line, last line, name)] of the functions and classes, outer ones first."""
    out, todo = [], [(ast.parse(src), "")]
    while todo:
        node, name = todo.pop()
        for n in ast.iter_child_nodes(node):
            inner = name
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{name}.{n.name}".lstrip(".")
                out.append((min([n.lineno] + [d.lineno for d in n.decorator_list]), n.end_lineno, inner))
            todo.append((n, inner))
    return sorted(out, key=lambda x: (x[0], -x[1]))


def place_of(lines, at, spans):
    """The function around a line, or "" at the top level. Outside Python it goes by indentation, so it is a guess."""
    if spans is not None:
        return next((n for a, b, n in reversed(spans) if a <= at <= b), "")
    names, depth = [], None
    for text in reversed(lines[:at]):
        indent = len(text) - len(text.lstrip())
        if not text.strip() or depth is not None and indent >= depth:
            continue
        m = HEAD.match(text) if len(text) < 300 else None
        name = m and next((g for g in m.groups() if g), None)
        if name and m["d"] and text[m.end("d"):].lstrip().startswith("(") and re.search(r"=>|\bfunction\b", text):
            name = None  # a call that takes a callback
        if name and name not in NOT_A_NAME and not (depth is None and m["d"] and not text.rstrip().endswith("{")):
            names.insert(0, name)
        joined = text.lstrip()[0] in ")}"  # the header it belongs to starts further up, at the same depth
        depth = indent + joined
        if not indent and not joined:
            break
    return ".".join(names)


def python_edits(src):
    """Yield (start, end, replacement) as byte offsets."""
    starts = [0]
    for line in src.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    pos = lambda n: starts[n.lineno - 1] + n.col_offset
    end = lambda n: starts[n.end_lineno - 1] + n.end_col_offset

    def between(a, b, old, new):
        i = src.find(old.encode(), end(a), pos(b))
        return [(i, i + len(old), new)] if i >= 0 else []

    tree = ast.parse(src)
    quiet = set()  # docstrings and annotations: changing them breaks nothing real
    for n in ast.walk(tree):
        for a in ("annotation", "returns"):
            if getattr(n, a, None) is not None:
                quiet.update(ast.walk(getattr(n, a)))
    for n in ast.walk(tree):
        if n in quiet:
            continue
        if isinstance(n, ast.Compare):
            left = n.left
            for op, right in zip(n.ops, n.comparators):
                if type(op) in CMP:
                    yield from between(left, right, *CMP[type(op)])
                left = right
        elif isinstance(n, ast.BinOp) and type(n.op) in BIN:
            if not (isinstance(n.op, ast.Mod) and isinstance(n.left, ast.Constant) and isinstance(n.left.value, str)):
                yield from between(n.left, n.right, *BIN[type(n.op)])
        elif isinstance(n, ast.BoolOp):
            old, new = ("and", "or") if isinstance(n.op, ast.And) else ("or", "and")
            for a, b in zip(n.values, n.values[1:]):
                yield from between(a, b, old, new)
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            yield pos(n), pos(n.operand), ""
        elif isinstance(n, ast.Constant) and isinstance(n.value, bool):
            yield pos(n), end(n), str(not n.value)
        elif isinstance(n, ast.Constant) and isinstance(n.value, int):
            yield pos(n), end(n), str(n.value + 1)
        elif isinstance(n, ast.Return) and n.value is not None and not (isinstance(n.value, ast.Constant) and n.value.value is None):
            yield pos(n), end(n), "return None"
        elif isinstance(n, ast.Raise) or (isinstance(n, ast.Expr) and isinstance(n.value, (ast.Call, ast.Await))):
            yield pos(n), end(n), "pass"


# Scanner for brace languages. It finds real operators; it is not a full parser.
WORDS = set("""return typeof case in of delete void throw new else do await yield instanceof if while for switch catch
    let const var default extends function class import export""".split())
MORE_WORDS = {".go": {"go", "defer", "range", "goto", "func"}, ".rs": {"match", "fn", "move", "mut"}, ".kt": {"when", "fun"},
              ".swift": {"func", "guard", "where"}, ".rb": {"and", "or", "not", "unless", "when", "def", "then"}}
PUNCT = ["...", "===", "!==", ">>>=", "**=", "<<=", ">>=", "&&=", "||=", "??=", ">>>", "=>", "==", "!=", "<=", ">=", "&&", "||",
         "??", "?.", "++", "--", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<", ">>", "**"]
NUM = re.compile(r"0[xX][\da-fA-F_]+\w*|0[bBoO][\d_]+\w*|(?:\d[\d_']*(?:\.\d[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?\w*")
IDENT = re.compile(r"[@#]?[^\W\d][\w$]*|[@#]?\$[\w$]*")
REGEX = re.compile(r"/(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/\w*")
PAIRS = {")": "(", "]": "[", "}": "{"}


class Tok:
    __slots__ = ("kind", "text", "s", "e", "nl", "skip", "match", "ctx", "colon", "up")

    def __init__(self, kind, text, s, e, nl):
        self.kind, self.text, self.s, self.e, self.nl = kind, text, s, e, nl
        self.skip, self.match, self.ctx, self.colon, self.up = False, None, None, None, None


class Scanner:
    def __init__(self, text, ext):
        self.t, self.ext, self.toks, self.nl = text, ext, [], True
        self.js, self.ts = ext in JS | TS, ext in TS
        self.words = WORDS | MORE_WORDS.get(ext, set())
        self.no_drop = self.words - {"await", "defer", "go"} | {"super", "console", "assert"}
        extra = ["<-", ":=", "&^"] if ext == ".go" else [] if self.js else ["->", "::", "?:", "!!"]
        self.punct = re.compile("|".join(map(re.escape, sorted(PUNCT + extra, key=len, reverse=True))) + r"|[^\w\s]")

    def add(self, kind, s, e):
        self.toks.append(Tok(kind, self.t[s:e], s, e, self.nl))
        self.nl = False
        return e

    def operand(self, i=None):
        """Does token i (default: the last one) end a value, so that an operator may follow?"""
        i = len(self.toks) - 1 if i is None else i
        if i < 0:
            return False
        k = self.toks[i]
        if k.skip or k.kind in ("num", "str", "regex", "end"):
            return True
        if k.kind == "id":
            return k.text not in self.words or (i > 0 and self.toks[i - 1].text in (".", "?."))
        if k.text == ")":
            j, depth = i, 0
            if k.match is None:
                while j >= 0:
                    depth += (self.toks[j].text == ")") - (self.toks[j].text == "(")
                    if not depth:
                        break
                    j -= 1
            else:
                j = k.match
            head = self.toks[j - 1] if j > 0 else None
            return not (head and head.text in ("if", "while", "for", "switch", "with")
                        and not (j > 1 and self.toks[j - 2].text in (".", "?.")))
        if k.text in ("++", "--", "!"):
            return self.operand(i - 1) and not k.nl
        return k.text in ("]", "}")

    def code(self, i, nested=False):
        t, n, depth = self.t, len(self.t), 0
        while i < n:
            c = t[i]
            if c == "\n":
                self.nl, i = True, i + 1
            elif c.isspace():
                i += 1
            elif t.startswith("//", i) or (c == "#" and self.comment_hash(i)):
                i = self.line_end(i)
            elif t.startswith("/*", i):
                e = t.find("*/", i + 2)
                e = n if e < 0 else e + 2
                self.nl, i = self.nl or "\n" in t[i:e], e
            elif c == "`" and self.js:
                i = self.template(i)
            elif c in "\"'`" or (c in "@$LRru" and self.prefix(i)):
                i = self.string(i)
            elif c.isdigit() or (c == "." and t[i + 1:i + 2].isdigit() and not self.operand()):
                i = self.add("num", i, NUM.match(t, i).end())
            elif IDENT.match(t, i):
                i = self.add("id", i, IDENT.match(t, i).end())
            elif c == "/" and self.regex_ok() and REGEX.match(t, i):
                i = self.add("regex", i, REGEX.match(t, i).end())
            elif c == "<" and self.js and self.ext != ".ts" and self.regex_ok() and self.try_jsx(i):
                i = self.after
            else:
                if c == "{":
                    depth += 1
                elif c == "}":
                    if nested and not depth:
                        return i
                    depth -= 1
                i = self.add("op", i, self.punct.match(t, i).end())
        return i

    def line_end(self, i):
        e = self.t.find("\n", i)
        return len(self.t) if e < 0 else e

    def comment_hash(self, i):
        if self.ext in HASH:
            return self.t[i:i + 2] != "#["
        return self.nl and (self.ext in C_LIKE or self.t[i:i + 2] == "#!")

    def prefix(self, i):
        return bool(re.compile(r"""(?:[@$]+|L|u8?|b?r#*|R)["']""").match(self.t, i)) and self.ext in GENERIC | C_LIKE

    def regex_ok(self):
        if self.toks and self.toks[-1].text == "}" and self.nl:
            return self.js
        return (self.js or self.ext == ".rb") and not self.operand()

    def string(self, i):
        t, s = self.t, i
        while t[i] not in "\"'`":
            i += 1
        q, head = t[i], t[s:i]
        if q == "'" and self.ext == ".rs" and not re.match(r"'(\\[^']+|[^\\'])'", t[i:i + 14]):
            return self.add("str", s, i + 1)  # lifetime
        raw = re.match(r'"([^()\\\s]*)\(', t[i:i + 20]) if head == "R" else None
        if raw:
            close, i = f'){raw.group(1)}"', i + 1
        elif "r" in head:
            close, i = '"' + "#" * head.count("#"), i + 1
        elif t.startswith('"""', i):
            close, i = '"""', i + 3
        elif q == "`":
            close, i = "`", i + 1
        else:
            i += 1
            while i < len(t) and t[i] != q and (t[i] != "\n" or "@" in head or self.ext in HASH):
                i += 1 if "@" in head or t[i] != "\\" else 2
            if "@" in head and t.startswith('""', i):
                return self.string(i + 1)
            return self.add("str", s, min(len(t), i + 1))
        e = t.find(close, i)
        return self.add("str", s, len(t) if e < 0 else e + len(close))

    def hole(self, i):
        """Code inside ${} or a JSX {}. i is at the brace; returns the position after its partner."""
        self.add("open", i, i + 1)
        i = self.code(i + 1, True)
        return self.add("close", i, min(len(self.t), i + 1))

    def template(self, i):
        t, s, i = self.t, i, i + 1
        self.add("open", s, i)
        while i < len(t) and t[i] != "`":
            if t[i] == "\\":
                i += 2
            elif t.startswith("${", i):
                i = self.hole(i + 1)
            else:
                i += 1
        self.add("close", min(i, len(t)), min(len(t), i + 1))
        return self.add("end", min(len(t), i + 1), min(len(t), i + 1))

    def try_jsx(self, i):
        keep, nl = len(self.toks), self.nl
        self.add("open", i, i + 1)
        self.after = self.jsx(i)
        if self.after is None:
            del self.toks[keep:]
            self.nl = nl
            return False
        self.add("close", self.after, self.after)
        self.add("end", self.after, self.after)
        return True

    def jsx(self, i):
        """Read one element from its '<'. Returns the position after it, or None if this is not JSX."""
        t, n = self.t, len(self.t)
        m = re.compile(r"<\s*([\w$.:-]*)").match(t, i)
        name, i = m.group(1), m.end()
        if name[:1].isdigit() or (not name and t[i:i + 1] != ">"):
            return None
        if t[i:i + 1] == "<":
            depth = 0
            while i < n:
                depth += (t[i] == "<") - (t[i] == ">" and t[i - 1] != "=")
                i += 1
                if not depth:
                    break
        while True:
            while i < n and t[i].isspace():
                i += 1
            if i >= n:
                return None
            if t.startswith("/>", i):
                return i + 2
            if t[i] == ">":
                i += 1
                break
            if t[i] == "{":
                i = self.hole(i)
            elif t[i] in "\"'":
                i = t.find(t[i], i + 1) + 1
                if not i:
                    return None
            elif t.startswith("/*", i):
                i = t.find("*/", i) + 2
            elif re.match(r"[\w$:=-]", t[i]):
                i += 1
            else:
                return None
        while i < n:
            if t[i] == "{":
                i = self.hole(i)
            elif t.startswith("</", i):
                m = re.compile(r"</\s*([\w$.:-]*)\s*>").match(t, i)
                return m.end() if m and m.group(1) == name else None
            elif t[i] == "<":
                i = self.jsx(i)
                if i is None:
                    return None
            else:
                i += 1
        return None

    # Second pass: pair brackets, then mark types, generics and imports as skipped.
    def run(self):
        self.code(0)
        stack = []
        for i, k in enumerate(self.toks):
            k.up = stack[-1] if stack else None
            if k.kind == "open" or (k.kind == "op" and k.text in ("(", "[", "{")):
                stack.append(i)
            elif k.kind == "close" or (k.kind == "op" and k.text in PAIRS):
                if stack:
                    k.match = stack.pop()
                    self.toks[k.match].match = i
                    k.up = self.toks[k.match].up
        self.toks.append(Tok("eof", "", len(self.t), len(self.t), True))
        self.context()
        return self

    def x(self, i):
        return self.toks[i].text if 0 <= i < len(self.toks) and self.toks[i].kind in ("op", "id") else ""

    def mark(self, a, b):
        for k in self.toks[a:b]:
            k.skip = True
        return b

    def close(self, i):
        return self.toks[i].match + 1 if self.toks[i].match else len(self.toks) - 1

    def starts(self, i):
        """Is token i the start of a statement?"""
        k, p = self.toks[i], self.toks[i - 1] if i else None
        if p is None or p.text in (";", "else", "do") or p.colon == "case" or (p.text == "{" and p.ctx == "block"):
            return True
        if p.text == "return" and self.js and k.nl:
            return True
        if p.text == ")" and p.kind == "op":
            return not self.operand(i - 1) or (k.nl and self.asi(i))
        return p.text == "}" and p.kind == "op" and (k.nl or p.match is not None and self.toks[p.match].ctx == "block") or (
            k.nl and self.asi(i) and (p.skip or self.operand(i - 1)))

    def asi(self, i):
        return self.ext not in C_LIKE | {".java", ".rs", ".dart", ".php"} and self.toks[i].kind not in ("op", "open")

    def context(self):
        toks, i, pend, modes, tern = self.toks, 0, None, {}, {}
        while i < len(toks) - 1:
            k, x, up, start = toks[i], self.x(i), toks[i].up, self.starts(i)
            where = toks[up].ctx if up is not None else "block"
            if start and where == "block":
                modes[up], tern[up] = None, 0
                stop = self.statement(i, x)
                if stop:
                    i = self.mark(i, stop)
                    continue
            if k.kind == "id" and self.x(i - 1) not in (".", "?.", "::") and self.x(i + 1) not in (":", ",", ")", "=", ";", "."):
                if x in (("class", "interface", "namespace", "module", "enum") if self.js else (
                        "class", "interface", "object", "trait", "namespace", "module", "impl", "enum", "struct", "union", "record")) and (
                        toks[i + 1].kind == "id" or (x in ("class", "struct") and self.x(i + 1) == "{")):
                    pend = "block" if x in ("namespace", "module") else "class"
                elif x in ("let", "const", "var") and self.js:
                    modes[up] = "name"
                elif x in ("case", "default"):
                    modes[up] = "case"
                elif x == "implements" and pend == "class":
                    stop = self.type(i + 1) if self.ts else i + 1
                    while self.ts and self.x(stop) == ",":
                        stop = self.type(stop + 1)
                    i = self.mark(i, stop)
                    continue
                elif self.ts and x in ("as", "satisfies") and self.operand(i - 1) and not k.nl:
                    stop = self.type(i + 1)
                    if stop > i + 1:
                        i = self.mark(i, stop)
                        continue
            if x == "default" and self.x(i + 1) == ":":
                modes[up] = "case"
            if x == "@interface" or (x[:1] == "@" and not self.js):
                i = self.mark(i, self.close(i + 1) if self.x(i + 1) == "(" else i + 1)
                continue
            if x == "<" and (self.ts or self.ext in GENERIC):
                stop = self.generics(i)
                if stop:
                    i = self.mark(i, stop)
                    continue
            if k.kind == "open":
                k.ctx, pend = "expr", None
            elif x == "{":
                k.ctx, pend = pend or self.brace(i), None
            elif x in ("(", "["):
                k.ctx = "round" if x == "(" else "square"
                if pend and self.ext in C_LIKE and x == "(":
                    pend = None
            elif x == "=" and modes.get(up) == "name":
                modes[up] = "init"
            elif x == "=" and pend and not self.js:
                pend = None
            elif x == ",":
                modes[up] = "name" if modes.get(up) == "init" else modes.get(up)
                tern[up] = 0
            elif x == ";":
                modes[up], tern[up], pend = None, 0, None
            elif x == "?" and self.x(i + 1) not in (":", ")", ",", "=", ";"):
                tern[up] = tern.get(up, 0) + 1
            elif x == ":":
                mode = modes.get(up)
                if tern.get(up):
                    tern[up] -= 1
                elif mode == "case":
                    k.colon, modes[up] = "case", None
                elif where == "object" and self.x(i - 1) != ")":
                    k.colon = "key"
                elif self.ts and (where in ("class", "round", "square") or mode == "name" or self.x(i - 1) == ")"):
                    stop = self.type(i + 1)
                    if stop > i + 1:
                        i = self.mark(i, stop)
                        continue
                else:
                    k.colon = "key"
            i += 1

    def brace(self, i):
        if not self.js:
            return "block" if self.x(i - 1) not in ("=", ",", "(", "[", "{") or self.ext in (".kt", ".swift", ".rb", ".scala") else "object"
        p = self.toks[i - 1] if i else None
        if p is None or p.skip or p.kind == "id":
            return "object" if p and not p.skip and p.text in ("return", "const", "let", "var", "in", "of", "typeof", "throw", "yield",
                                                               "default", "await", "case", "new") and not (p.text == "return" and self.toks[i].nl) else "block"
        if p.text in ("=>", ")", ";", "}", "]") or p.colon == "case":
            return "block"
        if p.text == "{":
            return p.ctx if p.ctx == "block" else "object"
        return "object"

    def statement(self, i, x):
        """End of an import, re-export or type-only statement starting at i, or None."""
        y, z = self.x(i + 1), self.toks[i + 1]
        if self.js:
            if x == "import" and y not in ("(", "."):
                return self.until(i, True)
            if x == "export" and (y in ("{", "*") or (y == "type" and self.x(i + 2) in ("{", "*"))):
                return self.until(i, True)
            if not self.ts:
                return None
            j = i
            while self.x(j) in ("export", "default"):
                j += 1
            a, b = self.x(j), self.toks[j + 1]
            if a == "type" and b.kind == "id" and self.x(j + 2) in ("=", "<"):
                j += 2
                j = self.generics(j, True) or j if self.x(j) == "<" else j
                return self.type(j + 1) if self.x(j) == "=" else None
            if a in ("interface", "declare") and b.kind == "id" and not b.nl:
                if a == "interface" and self.x(j + 2) == "<":
                    j = self.generics(j + 2, True) or j
                while a == "interface" and self.x(j) != "{" and j < len(self.toks) - 1:
                    j += 1
                return self.close(j) if a == "interface" else self.until(j, False)
            return None
        heads = {"import", "package", "using", "use", "namespace", "typedef", "extern"} if self.ext != ".go" else {"import", "package"}
        if x in heads and self.ext != ".rb" and not (x in ("using", "namespace", "extern", "typedef") and (y in ("(", "var") or self.block_soon(i))):
            return self.until(i, False)
        return None

    def block_soon(self, i):
        while i < len(self.toks) - 1 and self.x(i) not in (";", "{", "="):
            i += 1
        return self.x(i) == "{"

    def until(self, i, module):
        """Statement end: a semicolon, or a line break where the statement can stop."""
        j = i
        while j < len(self.toks) - 1:
            k = self.toks[j]
            if j > i and k.nl and self.asi(j) and self.x(j - 1) not in ("from", ",", "=", "import", "{"):
                return j
            if k.text == ";" and k.kind == "op":
                return j + 1
            if k.text in PAIRS and k.kind in ("op", "close"):
                return j
            j = self.close(j) if k.text in ("(", "[", "{") and k.kind == "op" else j + 1
        return j

    def generics(self, i, declared=False):
        """If the '<' at i opens type arguments, return the index after the matching '>'."""
        if self.ts and self.operand(i - 1) and not declared and self.toks[i - 1].kind != "id" and self.x(i - 1) != "]":
            return None
        if self.ts:
            j = i + 1
            while True:
                while self.x(j) in ("const", "in", "out") and self.toks[j + 1].kind == "id":
                    j += 1
                stop = self.type(j)
                if stop == j:
                    return None
                j = stop
                if self.x(j) == "=":
                    j = self.type(j + 1)
                if self.x(j) != ",":
                    break
                j += 1
                if self.x(j) == ">":
                    break
            if not self.split(j):
                return None
            j += 1
            nxt = self.toks[j]
            if declared or not self.operand(i - 1):
                return j
            fine = nxt.kind in ("eof", "open", "close") or nxt.nl or (nxt.kind == "op" and nxt.text not in ("[", "-", "+", "!", "~", "/", "<"))
            return j if fine or nxt.text in ("extends", "implements", "as", "satisfies") else None
        j, depth = i, 0
        while j < len(self.toks) - 1 and j < i + 400:
            k = self.toks[j]
            if k.kind == "op" and k.text == "<":
                depth += 1
            elif k.kind == "op" and set(k.text) == {">"}:
                depth -= len(k.text)
                if depth <= 0:
                    return j + 1 if not depth else None
            elif k.text in ("(", "[") and k.kind == "op":
                j = self.close(j) - 1
            elif k.kind == "op" and k.text not in (",", ".", "::", "?", "&", "*", ":", "->", "...", "&&") or (k.text == "&&" and self.ext not in C_LIKE):
                return None
            elif k.kind in ("open", "close", "regex", "end"):
                return None
            j += 1
        return None

    def split(self, j):
        """Make sure token j is a lone '>', cutting '>>' or '>=' in two."""
        k = self.toks[j]
        if k.kind != "op" or k.text[:1] != ">":
            return False
        if k.text != ">":
            rest = Tok("op", k.text[1:], k.s + 1, k.e, False)
            rest.up, k.text, k.e = k.up, ">", k.s + 1
            self.toks.insert(j + 1, rest)
            for q in self.toks:
                if q.match is not None and q.match > j:
                    q.match += 1
                if q.up is not None and q.up > j:
                    q.up += 1
        return True

    def type(self, i):
        """Index after the TypeScript type starting at i, or i if there is none."""
        j = i + 1 if self.x(i) in ("|", "&") else i
        while self.toks[j].kind == "id" and self.x(j) in ("keyof", "typeof", "readonly", "unique", "infer", "asserts", "abstract", "new") and (
                self.toks[j + 1].kind in ("id", "str", "open") or self.x(j + 1) in ("(", "[", "{", "<")):
            j += 1
        k, x = self.toks[j], self.x(j)
        if x == "<":
            j = self.generics(j, True)
            if not j or self.x(j) != "(":
                return i
            x = "("
        if x == "(":
            a, b = self.x(j + 1), self.x(j + 2)
            fn = a in (")", "...") or (self.toks[j + 1].kind == "id" and b in (":", ",", "?", "=", ")")) or a in ("{", "[")
            j = self.close(j)
            if fn and self.x(j) == "=>":
                stop = self.type(j + 1)
                return stop if stop > j + 1 else i
        elif x in ("{", "["):
            j = self.close(j)
        elif k.kind in ("str", "num"):
            j += 1
        elif x == "-" and self.toks[j + 1].kind == "num":
            j += 2
        elif k.kind == "open" and k.text == "`":
            j = self.close(j) + 1
        elif k.kind == "id":
            j += 1
            if x == "import" and self.x(j) == "(":
                j = self.close(j)
            while self.x(j) == "." and self.toks[j + 1].kind == "id":
                j += 2
            if self.x(j) == "<" and not self.toks[j].nl:
                j = self.generics(j, True) or j
        else:
            return i
        while self.x(j) == "[" and not self.toks[j].nl:
            j = self.close(j)
        if self.x(j) == "is" and not self.toks[j].nl:
            return self.type(j + 1)
        if self.x(j) in ("|", "&"):
            stop = self.type(j + 1)
            return stop if stop > j + 1 else j
        if self.x(j) == "extends" and not self.toks[j].nl or self.x(j) == "extends" and self.x(j - 1) != ")":
            stop = self.type(j + 1)
            if stop == j + 1:
                return j
            if self.x(stop) == "?":
                mid = self.type(stop + 1)
                return self.type(mid + 1) if self.x(mid) == ":" else j
            return stop
        return j

    # Third pass: the edits.
    def end_of_value(self, i):
        """Index after the expression starting at i."""
        j = i
        while j < len(self.toks) - 1:
            k = self.toks[j]
            if k.kind == "op" and not k.skip and (k.text in (";", ",") or k.text in PAIRS) or k.kind == "close":
                return j
            if j > i and k.nl and self.asi(j) and self.operand(j - 1) and not (k.skip and self.toks[j - 1].skip) and k.text not in ("in", "instanceof", "as", "satisfies"):
                return j
            j = self.close(j) if k.match and k.match > j else j + 1
        return j

    def call_end(self, i):
        """Index after a statement that is only a call, such as a.b(c).d(e), or None."""
        j = i + 1 if self.x(i) in ("await", "defer", "go") and self.toks[i + 1].kind == "id" else i
        if self.toks[j].kind != "id" or self.toks[j].skip or self.x(j) in self.no_drop or self.x(j)[0] == "@":
            return None
        j, called = j + 1, False
        while True:
            k = self.toks[j]
            if k.skip and not k.nl and k.kind != "eof" and (k.text == "<" or self.toks[j - 1].skip):
                j += 1
            elif k.kind == "op" and k.text in (".", "?.", "::", "->") and self.toks[j + 1].kind == "id":
                j, called = j + 2, False
            elif k.kind == "op" and k.text in ("(", "[") and not (k.nl and self.asi(j)):
                j, called = self.close(j), k.text == "("
            elif k.kind == "op" and k.text in ("?.", "!") and self.x(j + 1) in ("(", "[", "."):
                j += 1
            else:
                break
        k = self.toks[j]
        done = k.kind == "eof" or self.x(j) in (";", "}") or (k.nl and self.asi(j))
        return j if called and done else None

    def zero(self, i):
        """Replacement for the value returned at token i, or None when no safe one is obvious."""
        j = self.end_of_value(i + 1)
        first = self.toks[i + 1]
        if self.js:
            # true and false are flipped anyway; null to undefined is mostly noise.
            plain = first.text in ("undefined", "null", "true", "false") and j == i + 2
            return None if plain or first.text == "void" else "undefined"
        kind = None
        up = self.toks[i].up
        while up is not None:
            if self.toks[up].text == "{" and self.x(up - 1) in ("->", "=>"):
                break
            kind = self.result_type(up) if self.toks[up].text == "{" else None
            if kind:
                break
            up = self.toks[up].up
        if not kind:
            if j != i + 2:
                return None
            kind = ["string"] if first.kind == "str" and first.text[0] == '"' else ["int"] if first.kind == "num" else None
        if not kind:
            return None
        out = []
        for name in kind:
            if re.fullmatch(r"u?int(8|16|32|64)?(_t)?|uintptr|long|short|byte|rune|size_t|float(32|64)?|double", name):
                out.append("0")
            elif name in ("bool", "boolean", "_Bool"):
                out.append("false")
            elif name in ("string", "String"):
                out.append('""')
            elif name == "nil" or (name == "null" and self.ext in (".java", ".cs")):
                out.append(name)
            else:
                return None
        made = ", ".join(out)
        return None if made == self.t[first.s:self.toks[j - 1].e] else made

    def result_type(self, b):
        """Return types of the function whose body opens at b, if it is one."""
        if self.ext == ".go":
            j = b - 1
            while j >= 0 and self.x(j) != "func":
                if self.x(j) in (";", "=", ":=", "{") or self.toks[j].kind == "op" and self.x(j) == "}" and not self.toks[j].match:
                    return None
                j = self.toks[j].match if self.x(j) in PAIRS and self.toks[j].match is not None else j - 1
            if j < 0:
                return None
            j += 1
            if self.x(j) == "(" and self.toks[self.close(j)].kind == "id" and self.x(self.close(j) + 1) in ("(", "["):
                j = self.close(j)
            j += self.toks[j].kind == "id"
            if self.x(j) == "[":
                j = self.close(j)
            if self.x(j) != "(":
                return None
            j = self.close(j)
            span = self.toks[j:b]
            if self.x(j) == "(" and self.close(j) == b:
                span = self.toks[j + 1:b - 1]
            parts, cur = [], []
            for k in span:
                if k.text == "," and k.up == (j if self.x(j) == "(" else k.up):
                    parts.append(cur)
                    cur = []
                else:
                    cur.append(k)
            parts.append(cur)
            names = []
            for p in parts:
                if not p:
                    return None
                h = p[0].text
                names.append("nil" if h in ("*", "map", "error", "chan") or (h == "[" and p[1].text == "]") else h if len(p) == 1 else "?")
            return names
        if self.ext not in C_LIKE | {".java"}:
            return None
        j = b - 1
        while j > 0 and self.x(j) != ")" and (self.toks[j].kind == "id" or self.x(j) in (",", ".")):
            j -= 1
        if self.x(j) != ")" or not self.toks[j].match:
            return None
        j = self.toks[j].match - 1
        if self.toks[j].kind != "id" or self.x(j) in self.words or j < 1 or self.x(j - 1) in ("new", ".", "else"):
            return None
        k = self.toks[j - 1]
        if k.text in ("]", ">") or (k.skip and k.kind == "op"):
            return ["null"]
        if k.kind != "id" or k.text in ("public", "private", "protected", "static", "async"):
            return ["?"]
        return ["null"] if k.text[0].isupper() and k.text != "String" and len(k.text) > 1 and self.ext == ".java" else [k.text]

    def edits(self):
        """Yield (start, end, replacement) as character offsets."""
        swap = {"===": "!==", "!==": "===", "==": "!=", "!=": "==", "<=": "<", ">=": ">", "<": "<=", ">": ">=", "&&": "||",
                "||": "&&", "+": "-", "-": "+", "*": "/", "/": "*", "%": "*"}
        if self.js or self.ext == ".php":
            swap["??"] = "||"
        toks = self.toks
        for i, k in enumerate(toks[:-1]):
            if k.skip:
                continue
            x, before, after = k.text, toks[i - 1] if i else None, toks[i + 1]
            if k.kind == "op" and x in swap and before and self.operand(i - 1) and not after.skip:
                left, right = k.s > before.e, after.s > k.e
                if x == "*" and k.nl and before.text == "}":
                    continue  # a generator method
                if x == "*" and self.ext == ".go" and before.text == "]" and before.match is not None and (
                        before.match == i - 2 or self.x(before.match - 1) == "map" or not self.operand(before.match - 1)):
                    continue  # []*T or map[K]*V
                if not self.js and x == "*" and left != right or x in ("*", "&&") and self.x(i + 1) in (")", ",", ">", "*", "]", ";"):
                    continue  # a pointer or reference
                if x == "<" and self.x(i - 2) == "class" or (before.text == "operator" and not self.js):
                    continue
                if x in "+-*/%" and not self.js and "str" in (before.kind, after.kind):
                    continue
                yield k.s, k.e, swap[x]
            elif k.kind == "op" and x == "!" and not (before and self.operand(i - 1) and not k.nl) and self.x(i + 1) != "!":
                if (after.kind != "op" or after.text in ("(", "[")) and after.text != "function":
                    yield k.s, k.e, " " if before and before.e == k.s and before.kind == "id" else ""
            elif k.kind == "id" and self.x(i - 1) not in (".", "?.", "::") and after.colon != "key":
                if x in ("true", "false"):
                    yield k.s, k.e, "false" if x == "true" else "true"
                elif x == "return":
                    if after.kind == "eof" or self.x(i + 1) in (";", "}") or (after.nl and self.asi(i + 1)):
                        continue
                    j, new = self.end_of_value(i + 1), self.zero(i)
                    while self.ext == ".go" and self.x(j) == ",":
                        j = self.end_of_value(j + 1)
                    if new and self.x(j) != ",":
                        yield k.s, toks[j - 1].e, "return " + new
                elif self.starts(i) and (toks[k.up].ctx if k.up is not None else "block") == "block":
                    j = self.call_end(i)
                    if j:
                        yield k.s, toks[j - 1].e, ";" if self.js and self.x(j) != ";" else ""
            if k.kind == "num" and self.x(i - 1) != "." and after.colon != "key":
                m = re.fullmatch(r"(0[xX][\da-fA-F_]+?|0|[1-9][\d_']*)([nLuU]*|[ui](?:8|16|32|64|size))", x)
                if m:
                    yield k.s, k.e, str(int(re.sub("[_']", "", m.group(1)), 0) + 1) + m.group(2)


def other_edits(src, ext):
    """Yield (start, end, replacement) as byte offsets."""
    text = src.decode("utf-8")
    at = None if text.isascii() else [0]
    if at:
        for c in text:
            at.append(at[-1] + len(c.encode()))
    for s, e, new in Scanner(text, ext).run().edits():
        yield (at[s], at[e], new) if at else (s, e, new)


def changed_lines(path, ref):
    try:
        out = subprocess.run(["git", "diff", "--no-color", "--no-ext-diff", "-U0", ref, "--", str(path)], capture_output=True)
    except FileNotFoundError:
        fail("--since needs git")
    if out.returncode:
        fail(out.stderr.decode("utf-8", "replace").strip())
    lines = set()
    for a, n in re.findall(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", out.stdout.decode("utf-8", "replace"), re.M):
        lines.update(range(int(a), int(a) + int(n or 1)))
    return lines


def build(files, since):
    out = []
    for f in files:
        p = Path(f)
        if not p.is_file():
            fail(f"no such file, or not a regular file: {f}")
        try:
            p = p.resolve().relative_to(ROOT)  # from here on only this path inside the copy is used
        except ValueError:
            fail(f"{f} is outside this project ({ROOT}). Nothing was changed; run from the project root")
        f = str(p)
        if p.suffix != ".py" and p.suffix.lower() not in KNOWN:
            fail(f"can't break {p.suffix or 'this kind of'} files: {f}")
        src = p.read_bytes()
        keep = changed_lines(p, since) if since else None
        try:
            edits = list(dict.fromkeys(python_edits(src) if p.suffix == ".py" else other_edits(src, p.suffix.lower())))
        except (SyntaxError, ValueError) as e:
            fail(f"can't read {f}: {e}")
        texts = src.decode("utf-8", "replace").split("\n")
        spans = python_places(src) if p.suffix == ".py" else None
        lines, sha = src.split(b"\n"), hashlib.sha1(src).hexdigest()
        show = lambda b: b.decode("utf-8", "replace").strip()
        for s, e, new in edits:
            line = src.count(b"\n", 0, s) + 1
            if keep is not None and line not in keep:
                continue
            made = src[:s] + new.encode() + src[e:]
            if p.suffix == ".py":
                try:
                    compile(made, f, "exec")
                except (SyntaxError, ValueError):
                    continue
            key = f"{f}|{s}|{e}|{new}|{sha}"
            out.append({"id": hashlib.sha1(key.encode()).hexdigest()[:7], "file": f, "line": line, "in": place_of(texts, line, spans), "start": s, "end": e, "new": new, "sha": sha,
                        "before": show(lines[line - 1]), "after": show(made.split(b"\n")[line - 1]) or "(removed)"})
    return out


TICK = 30  # seconds between progress lines


def span(seconds):
    seconds = max(1, round(seconds))
    return f"{seconds} s" if seconds < 90 else f"{seconds / 60:.0f} min"


class Progress:
    """Says how long the run will take, then how far it is."""

    def __init__(self, count, copies, first, a):
        self.count, self.copies, self.done, self.survived, self.begin, self.over = count, copies, 0, 0, time.monotonic(), threading.Event()
        total = first * -(-count // copies)
        self.say(f"the tests pass in {first:.1f} s; {count} breaks, {copies} at a time: about {span(total)}")
        if total > 300:
            tips = ["name only the test files for this code in --test", "make the tests stop at the first failure (pytest -x, --bail)"]
            tips += [] if a.since or a.survivors else ["--since main for changed lines only"]
            tips += [f"--max {max(10, int(count * 240 / total))} for a sample of about 4 min"] if int(count * 240 / total) >= 10 else []
            tips += [f"--jobs {os.cpu_count()}"] if copies < min(count, (os.cpu_count() or 1) - 1) else []
            self.say("to make it shorter: " + "; ".join(tips))
        threading.Thread(target=self.tick, daemon=True).start()

    @staticmethod
    def say(text):
        print(text, file=sys.stderr, flush=True)

    def add(self, survived):
        with Safety.lock:
            self.done += 1
            self.survived += survived

    def tick(self):
        while not self.over.wait(TICK):
            used = time.monotonic() - self.begin
            left = f", about {span(used / self.done * (self.count - self.done))} left" if self.done else ""
            self.say(f"{self.done} of {self.count} done, {self.survived} survived{left}")


def show(left):
    """Survivors in the order of the code, under the function they are in."""
    head = line = None
    for m in sorted(left, key=lambda m: (m["file"], m["line"], m.get("start", 0))):
        if head != (m["file"], m.get("in", "")):
            head, line = (m["file"], m.get("in", "")), None
            print(f"\n{m['file']}" + (f"  in {head[1]}" if head[1] else ""))
        if line != m["line"]:
            line = m["line"]
            print(f"  line {line}: {m['before']}")
        print(f"    {m['id']}  {m['after']}")


def some(names):
    names = sorted(names)
    return ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")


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


safe, STOP = None, threading.Event()


STRIP = 'require("module").stripTypeScriptTypes(require("fs").readFileSync(0, "utf8"), {mode: "transform"})'
COMPILE = re.compile(r"""ERR_(?:INVALID|UNSUPPORTED)_TYPESCRIPT_SYNTAX|error\ TS\d+|Transform\ failed\ with\ \d+\ error|PARSE_ERROR
    |\[(?:build|setup)\ failed\]|COMPILATION\ ERROR|[Cc]ompilation\ failed|error\ CS\d+|error\[E\d+\]|could\ not\ compile
    |\.java:\d+:\ error:|\.(?:go|c|h|cc|cpp|cxx|hpp|hh|swift):\d+:\d+:\ (?:fatal\ )?error:|^e:\ .*\.kt""", re.X | re.M)


def parses(cmd, code, cwd, env):
    code = safe.run(["node", *cmd], cwd, env, 20, given=code)[0]
    return None if code in (None, 127) else code == 0


def checker(name, code, cwd, env):
    """The node command that can tell good syntax from bad for this file, or None."""
    ext = Path(name).suffix.lower()
    if ext not in JS | TS:
        return None
    for cmd in ([["-e", STRIP]] if ext in TS else [["--check", "-"], ["--check", "--input-type=module", "-"]]):
        if parses(cmd, code, cwd, env) and parses(cmd, code + b"\n)(", cwd, env) is False:
            return cmd
    return None


def broken(out, base, name, checked):
    """Did this run fail because the changed file could not be compiled, rather than because a test noticed?"""
    if any(m not in base for m in COMPILE.findall(out)):
        return True
    if checked or Path(name).suffix.lower() not in JS | TS:
        return False
    for m in re.finditer(r"Syntax ?Error\b", out):
        near = out[max(0, m.start() - 600):m.end() + 600]
        # A stack frame in the file means it loaded and threw at run time, as JSON.parse does.
        if Path(name).name in near and not re.search(r"^\s*(?:at|❯) .*" + re.escape(Path(name).name), near, re.M):
            return True
    return False


def load():
    safe.state(STATE)
    if STATE.exists() and not STATE.is_file():
        fail(f"{STATE} is not a regular file")
    if not STATE.exists():
        return {"results": [], "ignored": {}}
    try:
        old = json.loads(STATE.read_text(encoding="utf-8"))
        old["results"], old["ignored"]
        return old
    except (ValueError, KeyError, TypeError):
        fail(f"{STATE} is damaged; move it away and run again")


def main():
    ap = argparse.ArgumentParser(description=__doc__, epilog="Exit codes: 0 every counted break was caught, 1 some survived, 2 could not check.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="mutate files and run the tests against each mutant")
    r.add_argument("files", nargs="+")
    r.add_argument("--test", required=True, help="test command; exit 0 means pass")
    r.add_argument("--since", help="only mutate lines changed since this git ref")
    r.add_argument("--max", type=int, default=100, help="most mutants to try; more are sampled (default 100)")
    r.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) - 1), help="copies to test at once")
    r.add_argument("--timeout", type=int, default=60, help="seconds per test run; a hang counts as caught (default 60)")
    r.add_argument("--survivors", action="store_true", help="only retry mutants that survived last time")
    Safety.options(r)
    i = sub.add_parser("ignore", help="mark a mutant that changes nothing observable")
    i.add_argument("id")
    i.add_argument("reason")
    a = ap.parse_args()
    global safe
    safe = Safety(ROOT, a, fail)
    old = load()

    if a.cmd == "ignore":
        if not any(m["id"] == a.id and m["status"] == "survived" for m in old["results"]):
            fail("that id is not a current survivor")
        with safe.locked(STATE):
            old = load()
            old["ignored"][a.id] = a.reason
            Safety.write(STATE, json.dumps(old, indent=1))
        return print(f"{a.id} ignored: {a.reason}")

    if min(a.max, a.jobs, a.timeout) < 1:
        fail("--max, --jobs and --timeout must be at least 1")
    every = build(a.files, a.since)
    live = [m for m in every if m["id"] not in old["ignored"]]
    if a.survivors:
        prev = {m["id"] for m in old["results"] if m["status"] == "survived"} - set(old["ignored"])
        if old["results"] and not prev:
            print("no survivors left from the last run")
            return
        live = [m for m in live if m["id"] in prev]
        if len(live) < len(prev):
            fail(f"{len(prev) - len(live)} of {len(prev)} survivors not found: the code changed or a file is missing from the command. "
                 "Run again without --survivors")
    total = len(live)
    if not total:
        fail("nothing to mutate, so nothing was checked")
    if total > a.max:
        live = sorted(random.Random(7).sample(live, a.max), key=lambda m: (m["file"], m["start"]))

    files, copies = safe.survey(), min(a.jobs, len(live))
    missing = {m["file"] for m in live} - {rel for kind, rel, _ in files if kind == "file"}
    if missing:
        fail(f"{some(missing)} is in a folder that is not copied, such as node_modules")
    safe.check_size([(files, copies)])

    def test(d):
        code, out, _ = safe.run(safe.rewrite(a.test, d), d, safe.env(d), a.timeout)
        return code, out

    with safe.temp("mutate-") as tmp:
        pool = Queue()
        for k in range(copies):
            safe.copy(tmp / str(k), files)
            pool.put(tmp / str(k))
        first = pool.get()
        begin = time.monotonic()
        code, base = test(first)
        took = time.monotonic() - begin
        pool.put(first)
        if code != 0:
            names = safe.missing(base)
            fail((f"the tests name {', '.join(names)}, which was left out. Give a test value: --env {names[0]}=test\n" if names else "")
                 + f"tests must pass before mutating ({'timed out' if code is None else f'exit {code}'}):\n{base[-1500:]}")
        check = {f: checker(f, (ROOT / f).read_bytes(), first, safe.env(first)) for f in {m["file"] for m in live}}

        def trial(m):
            m = check_one(m)
            progress.add(m.get("status") == "survived")
            return m

        def check_one(m):
            if STOP.is_set():
                return m
            d = pool.get()
            cmd, src = check[m["file"]], (ROOT / m["file"]).read_bytes()
            made = src[:m["start"]] + m["new"].encode() + src[m["end"]:]
            try:
                if hashlib.sha1(src).hexdigest() != m["sha"]:
                    fail(f"{m['file']} was edited during the run; run again")
                if cmd and parses(cmd, made, d, safe.env(d)) is False:
                    return {**m, "status": "invalid"}
                safe.target(d, m["file"]).write_bytes(made)
                try:
                    code, out = test(d)
                finally:
                    safe.target(d, m["file"]).write_bytes(src)
            finally:
                pool.put(d)
            if code and (broken(out, base, m["file"], cmd) or set(safe.missing(out)) - set(safe.missing(base))):
                return {**m, "status": "invalid"}
            return {**m, "status": "survived" if code == 0 else "timeout" if code is None else "caught"}

        progress = Progress(len(live), copies, took, a)
        with ThreadPoolExecutor(pool.qsize()) as ex:
            try:
                res = list(ex.map(trial, live))
            except BaseException:
                STOP.set()
                for p in list(safe.running):
                    safe.stop(p)
                raise
            finally:
                progress.over.set()

    with safe.locked(STATE):
        now = load()
        if a.survivors:
            done = {m["id"]: m for m in res}
            merged = [done.get(m["id"], m) for m in now["results"]]
        else:
            merged = res
        mine = {m["file"] for m in res}
        # Results that another run saved while this one was working are kept, unless they are for the same files.
        others = [] if a.survivors or now["results"] == old["results"] else [m for m in now["results"] if m["file"] not in mine]
        Safety.write(STATE, json.dumps({"results": merged + others, "ignored": now["ignored"]}, indent=1))
    left = [m for m in merged if m["status"] == "survived" and m["id"] not in old["ignored"]]
    counted = [m for m in merged if m["id"] not in old["ignored"] and m["status"] != "invalid"]
    invalid = sum(m["status"] == "invalid" for m in merged)
    show(left)
    if not counted:
        fail(f"none of the {invalid} mutants compiled, so nothing was checked")
    note = f" (sampled from {total})" if total > len(live) else ""
    print(f"\ncaught {len(counted) - len(left)}/{len(counted)} = {100 * (len(counted) - len(left)) // len(counted)}%{note}, "
          f"{len(left)} survived, {len(old['ignored'])} ignored, {invalid} invalid (did not compile, not counted)")
    sys.exit(1 if left else 0)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        fail(f"unexpected {type(e).__name__}: {e}")
