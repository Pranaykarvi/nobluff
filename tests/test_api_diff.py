import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
PACK = HERE / "skills" / "api-diff" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE / "scripts") / "apidiff.py"


def git(d, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                          cwd=d, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode()


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()

    def write(self, files):
        for p, text in files.items():
            f = self.d / p
            if text is None:
                f.unlink()
                continue
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(textwrap.dedent(text) if isinstance(text, str) else json.dumps(text, indent=1))

    def run_tool(self, *args, cwd=None):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        r = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd or self.d, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return r.returncode, r.stdout.decode() + r.stderr.decode()

    def repo(self, files):
        git(self.d, "init", "-q", "-b", "main")
        self.write(files)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "old")

    def diff(self, old, new, *args):
        """Commit old, write new to the working files. Returns (exit code, {level: ['name: message']}, raw)."""
        self.repo({"README": "x", **old})
        self.write({"README": "y", **new})
        code, out = self.run_tool("--old", "HEAD", "--json", *args)
        self.assertNotIn("Traceback", out)
        if code == 2 and out.startswith("error"):
            return code, {}, out
        data = json.loads(out)
        got = {"breaking": [], "check": [], "added": []}
        for f in data["findings"]:
            got[f["level"]].append(f"{f['name']}: {f['message']}")
        return code, got, data

    def py(self, old, new, **more):
        return self.diff({"shop.py": old}, {"shop.py": new, **more})

    def has(self, items, *parts):
        self.assertTrue(any(all(p in i for p in parts) for i in items), f"{parts} not in {items}")

    def quiet(self, got):
        self.assertEqual((got["breaking"], got["check"]), ([], []))


class Functions(Base):
    def test_removed_function_and_exit_code(self):
        code, got, data = self.py("def a(): pass\ndef b(): return 1\n", "def a(): pass\n")
        self.assertEqual(code, 1)
        self.has(got["breaking"], "shop.b", "removed")
        self.assertEqual(data["findings"][0]["old"], "shop.py:2")

    def test_rename_is_named(self):
        code, got, _ = self.py("def fetch(u): return u + 1\n", "def load(u): return u + 1\n")
        self.has(got["breaking"], "renamed to load")

    def test_alias_keeps_old_name(self):
        code, got, _ = self.py("def fetch(u): return u + 1\n", "def load(u): return u + 1\nfetch = load\n")
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_parameter_breaks(self):
        cases = [
            ("a, b", "a", "'b' removed"),
            ("a, b", "a, c", "renamed to 'c'"),
            ("a, b", "b, a", "reordered"),
            ("a", "a, b", "new required parameter 'b'"),
            ("a, b=1", "a, b", "lost its default"),
            ("a, b=1", "a, *, b=1", "keyword-only"),
            ("a, b=1", "a, new=0, b=1", "inserted before 'b'"),
            ("a, **kw", "a", "**kw removed"),
            ("a, *rest", "a", "*rest removed"),
            ("a", "a, /", "positional-only"),
        ]
        old = "".join(f"def f{i}({a}): pass\n" for i, (a, _, _) in enumerate(cases))
        new = "".join(f"def f{i}({b}): pass\n" for i, (_, b, _) in enumerate(cases))
        _, got, _ = self.py(old, new)
        for i, c in enumerate(cases):
            self.has(got["breaking"], f"shop.f{i}()", c[2])
        self.assertEqual(len(got["breaking"]), len(cases), got["breaking"])

    def test_silent_shift_only_when_a_call_can_still_run(self):
        _, got, _ = self.py("def f(a, b): pass\ndef g(a, b=1): pass\ndef h(a, b=1): pass\n",
                            "def f(new, a, b): pass\ndef g(new, a, b=1): pass\ndef h(a, new, b=1, *, key): pass\n")
        loud = [x for x in got["breaking"] if "SILENT" in x]
        self.assertEqual(len(loud), 1, got["breaking"])
        self.has(loud, "shop.g()", "'a' in 'new'")
        self.has(got["breaking"], "shop.f()", "existing calls fail")

    def test_compatible_parameter_changes(self):
        code, got, _ = self.py("def f(a, *, b=1): pass\ndef g(a, /): pass\ndef h(a, b): pass\n",
                               "def f(a, b=1, *, c=None): pass\ndef g(renamed, /): pass\ndef h(a, b=2, *more, **kw): pass\n")
        self.assertEqual(code, 0)
        self.quiet(got)
        self.has(got["added"], "new optional parameter 'c'")

    def test_default_is_a_check_not_a_break(self):
        code, got, _ = self.py("def f(t=30): pass\n", "def f(t=5): pass\n")
        self.assertEqual((code, got["breaking"]), (0, []))
        self.has(got["check"], "30 to 5")

    def test_strict(self):
        self.repo({"shop.py": "X = 1\n"})
        self.write({"shop.py": "X = 2\n"})
        self.assertEqual(self.run_tool("--old", "HEAD")[0], 0)
        self.assertEqual(self.run_tool("--old", "HEAD", "--strict")[0], 1)

    def test_formatting_only(self):
        code, got, _ = self.py("def f(a='x', b = (1,2)): return a\n", 'def f(\n    a="x",\n    b=(1, 2),\n):\n    """Doc."""\n    return a\n')
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_async(self):
        _, got, _ = self.py("def f(): pass\nasync def g(): pass\n", "async def f(): pass\ndef g(): pass\n")
        self.has(got["breaking"], "shop.f()", "became async")
        self.has(got["breaking"], "shop.g()", "no longer async")

    def test_annotations(self):
        old = """
            from typing import Optional, List
            def same(a: Optional[int], b: List[str]) -> "Optional[str]": pass
            def wider(a: int, b: list) -> float: pass
            def narrow(a: Optional[int]) -> str: pass
            """
        new = """
            from typing import Sequence
            def same(a: int | None, b: list[str]) -> str | None: pass
            def wider(a: float | str, b: Sequence) -> int: pass
            def narrow(a: int) -> str | None: pass
            """
        code, got, _ = self.py(old, new)
        self.assertEqual((code, got["breaking"]), (0, []))
        self.assertEqual(len(got["check"]), 2, got["check"])
        self.has(got["check"], "'a' narrowed")
        self.has(got["check"], "may now also return None")

    def test_type_aliases_and_base_classes(self):
        code, got, _ = self.py("from typing import Union\nURL = Union[str, bytes]\nclass App: pass\nclass Web(App): pass\ndef f(u: URL, a: Web): pass\n",
                               "class App: pass\nclass Web(App): pass\nfrom typing import Union\nURL = Union[str, bytes]\ndef f(u: str | bytes | None, a: App): pass\n")
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_overload_uses_the_real_signature(self):
        src = "from typing import overload\n@overload\ndef f(a: int) -> int: ...\n@overload\ndef f(a: str) -> str: ...\ndef f(a, b=1): pass\n"
        _, got, _ = self.py(src, src.replace("@overload\ndef f(a: str) -> str: ...\n", ""))
        self.assertEqual(got["breaking"], [])
        self.has(got["check"], "overload")


class Modules(Base):
    def test_move_with_reexport_is_fine(self):
        body = "def f(a): return a\nclass C:\n    def m(self): pass\n"
        code, got, _ = self.diff({"pkg/__init__.py": "from .core import f, C\n", "pkg/core.py": body},
                                 {"pkg/_impl.py": body, "pkg/core.py": "from ._impl import f, C\n"})
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_module_gone_but_front_door_works(self):
        body = "def f(a): return a\n"
        code, got, _ = self.diff({"pkg/__init__.py": "from .core import f\n", "pkg/core.py": body},
                                 {"pkg/_core.py": body, "pkg/core.py": None, "pkg/__init__.py": "from ._core import f\n"})
        self.assertEqual((code, got["breaking"]), (0, []))
        self.has(got["check"], "pkg.core", "still importable from pkg")

    def test_dropped_reexport_breaks(self):
        code, got, _ = self.diff({"pkg/__init__.py": "from .core import f, g\n", "pkg/core.py": "def f(): pass\ndef g(): pass\n"},
                                 {"pkg/__init__.py": "from .core import f\n"})
        self.assertEqual(code, 1)
        self.has(got["breaking"], "pkg.g", "now at pkg.core.g")

    def test_change_seen_through_private_module_once(self):
        _, got, _ = self.diff({"pkg/__init__.py": "from ._a import f\n", "pkg/api.py": "from . import f\n__all__ = ['f']\n", "pkg/_a.py": "def f(a, b): pass\n"},
                              {"pkg/_a.py": "def f(a): pass\n"})
        self.assertEqual(len(got["breaking"]), 1)
        self.has(got["breaking"], "pkg.f()", "'b' removed")

    def test_private_names_and_tests_ignored(self):
        old = {"shop.py": "import os\n__all__ = ['f']\ndef f(): pass\ndef helper(a): pass\n", "lib.py": "def _p(a): pass\ndef q(): pass\n",
               "tests/test_x.py": "def helper(a): pass\n", "_priv.py": "def f(a): pass\n"}
        code, got, _ = self.diff(old, {"shop.py": "__all__ = ['f']\ndef f(): pass\n", "lib.py": "def _p(): pass\ndef q(): pass\n",
                                       "tests/test_x.py": "x = 1\n", "_priv.py": "y = 1\n"})
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_all_shrinks(self):
        _, got, _ = self.py("__all__ = ['f']\n__all__ += ['g']\ndef f(): pass\ndef g(): pass\n", "__all__ = ['f']\ndef f(): pass\ndef g(): pass\n")
        self.assertEqual(got["breaking"], [])
        self.has(got["check"], "g no longer in __all__")

    def test_star_reexport_and_src_layout_move(self):
        body = "def f(a): pass\ndef g(): pass\n"
        code, got, _ = self.diff({"pkg/__init__.py": "from .core import *\n", "pkg/core.py": body},
                                 {"pkg/__init__.py": None, "pkg/core.py": None, "src/pkg/__init__.py": "from .core import *\n", "src/pkg/core.py": body})
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_module_becomes_package(self):
        code, got, _ = self.diff({"shop.py": "def f(): pass\n"}, {"shop.py": None, "shop/__init__.py": "from .f import f\n", "shop/f.py": "def f(): pass\n"})
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_lazy_module_is_unsure(self):
        code, got, _ = self.py("def f(): pass\ndef g(): pass\n", "def g(): pass\ndef __getattr__(n): return LAZY[n]\n")
        self.assertEqual((code, got["breaking"]), (0, []))
        self.has(got["check"], "shop.f")

    def test_try_import_fallback(self):
        src = "try:\n    from fast import dumps\nexcept ImportError:\n    def dumps(x): pass\n"
        code, got, _ = self.py(src + "def f(): pass\n", src + "def f(): return 1\n")
        self.quiet(got)

    def test_two_packages_with_one_name(self):
        old = {"a/lib/__init__.py": "def f(x): pass\n", "b/lib/__init__.py": "def f(x, y): pass\n"}
        code, got, _ = self.diff(old, {"b/lib/__init__.py": "def f(x): pass\n"})
        self.assertEqual(len(got["breaking"]), 1)


class Classes(Base):
    def test_members(self):
        old = """
            class C:
                limit = 5
                def __init__(self, a): self.a = a; self.b = 1
                @property
                def size(self): return 1
                def run(self): pass
                def stop(self): pass
                @staticmethod
                def make(x): pass
                def __enter__(self): pass
                def _hidden(self): pass
            """
        new = """
            class C:
                limit = 5
                def __init__(self, a, z): self.a = a
                def size(self): return 1
                @property
                def run(self): pass
                def make(self, x): pass
            """
        _, got, _ = self.py(old, new)
        b = got["breaking"]
        self.has(b, "shop.C()", "new required parameter 'z'")
        self.has(b, "shop.C.size", "was a property, now a method")
        self.has(b, "shop.C.run", "now a property")
        self.has(b, "shop.C.stop", "method removed")
        self.has(b, "shop.C.make()", "needs an instance")
        self.has(b, "shop.C.__enter__")
        self.has(got["check"], "shop.C.b", "no longer set")
        self.assertEqual(len(b), 6, b)

    def test_method_moved_to_base(self):
        code, got, _ = self.py("class A: pass\nclass C(A):\n    def m(self, x): pass\n", "class A:\n    def m(self, x): pass\nclass C(A): pass\n")
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_external_base_may_provide(self):
        code, got, _ = self.py("from x import B\nclass C(B):\n    def m(self): pass\n", "from x import B\nclass C(B): pass\n")
        self.assertEqual((code, got["breaking"]), (0, []))
        self.has(got["check"], "confirm B")

    def test_removed_base(self):
        _, got, _ = self.py("class E(ValueError): pass\nclass F(E): pass\n", "class E(Exception): pass\nclass F(E): pass\n")
        self.assertEqual(len(got["breaking"]), 1, got["breaking"])
        self.has(got["breaking"], "shop.E", "ValueError")

    def test_deeper_base_is_fine(self):
        code, got, _ = self.py("class E(LookupError): pass\nclass F(E): pass\n", "class E(KeyError): pass\nclass M(E): pass\nclass F(M): pass\n")
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_dataclass(self):
        old = "from dataclasses import dataclass, field\n@dataclass\nclass P:\n    x: int\n    y: int = 0\n    tags: list = field(default_factory=list)\n"
        _, got, _ = self.py(old, old.replace("    y: int = 0\n", "").replace("@dataclass\n", "@dataclass(frozen=True)\n"))
        self.has(got["breaking"], "field 'y' removed")
        self.has(got["breaking"], "frozen")
        self.assertEqual(len(got["breaking"]), 2, got["breaking"])

    def test_dataclass_to_plain_class(self):
        code, got, _ = self.py("from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\n    y: int = 0\n",
                               "class P:\n    def __init__(self, x: int, y: int = 0):\n        self.x = x\n        self.y = y\n")
        self.assertEqual((code, got["breaking"]), (0, []))
        self.assertEqual(len(got["check"]), 1, got["check"])

    def test_required_dataclass_field(self):
        old = "from dataclasses import dataclass\n@dataclass\nclass P:\n    x: int\n"
        _, got, _ = self.py(old, old + "    y: int\n")
        self.has(got["breaking"], "new required field 'y'")

    def test_required_field_before_optional_ones(self):
        old = "from dataclasses import dataclass\n@dataclass\nclass Entry:\n    amount: int\n    note: str = ''\n"
        new = old.replace("    note", "    category: str\n    note")
        _, got, _ = self.py(old, new)
        self.assertEqual(len(got["breaking"]), 1, got["breaking"])
        self.has(got["breaking"], "new required field 'category'", "SILENT WRONG VALUE", "stores 'note' in 'category'", "fewer values fail", "placing it last")
        was, now = {}, {}
        exec(old, was)
        exec(new, now)
        self.assertEqual(was["Entry"](5, "rent").note, "rent")
        self.assertEqual(now["Entry"](5, "rent").category, "rent")
        self.assertRaises(TypeError, now["Entry"], 5)

    def test_enum(self):
        _, got, _ = self.py("from enum import Enum\nclass S(str, Enum):\n    A = 'a'\n    B = 'b'\n    C = 'c'\n",
                            "from enum import StrEnum\nclass S(StrEnum):\n    A = 'a'\n    B = 'x'\n    D = 'd'\n")
        self.assertEqual(len(got["breaking"]), 1, got["breaking"])
        self.has(got["breaking"], "shop.S.C", "enum member removed")
        self.has(got["check"], "shop.S.B", "'b' to 'x'")
        self.has(got["added"], "shop.S.D")

    def test_new_abstract_method(self):
        old = "from abc import ABC, abstractmethod\nclass P(ABC):\n    @abstractmethod\n    def a(self): ...\n"
        _, got, _ = self.py(old, old + "    @abstractmethod\n    def b(self): ...\n")
        self.has(got["breaking"], "shop.P.b", "new abstract method")

    def test_namedtuple(self):
        _, got, _ = self.py("from collections import namedtuple\nP = namedtuple('P', 'x y')\n", "from collections import namedtuple\nP = namedtuple('P', 'x y z')\n")
        self.has(got["breaking"], "new required field 'z'")


class CommandLines(Base):
    def test_argparse(self):
        old = """
            import argparse
            def main():
                p = argparse.ArgumentParser()
                p.add_argument("--out", "-o", default="a")
                p.add_argument("--old-flag", action="store_true")
                p.add_argument("--fmt", choices=["json", "xml"])
                sub = p.add_subparsers()
                r = sub.add_parser("run")
                r.add_argument("--fast", action="store_true")
                g = sub.add_parser("gone")
            """
        new = """
            import argparse
            def main():
                p = argparse.ArgumentParser()
                p.add_argument("--out", default="b")
                p.add_argument("--fmt", choices=["json", "csv"])
                p.add_argument("--token", required=True)
                sub = p.add_subparsers()
                r = sub.add_parser("run")
                r.add_argument("target")
                r.add_argument("--fast", action="store_true")
            """
        code, got, _ = self.diff({"cli.py": old}, {"cli.py": new})
        b = got["breaking"]
        self.has(b, "spelling -o of --out removed")
        self.has(b, "--old-flag removed")
        self.has(b, "--fmt no longer accepts xml")
        self.has(b, "new required option --token")
        self.has(b, "cli.py gone: command removed")
        self.has(b, "cli.py run: new required argument target")
        self.has(got["check"], "default of --out")
        self.assertEqual(len(b), 6, b)

    def test_abbreviated_flag(self):
        src = "import argparse\np = argparse.ArgumentParser(%s)\np.add_argument('%s')\n"
        old = {"a.py": src % ("", "--cat"), "off.py": src % ("allow_abbrev=False", "--cat"), "two.py": src % ("", "--cat")}
        new = {"a.py": src % ("", "--category"), "off.py": src % ("allow_abbrev=False", "--category"),
               "two.py": src % ("", "--category") + "p.add_argument('--catalog')\n"}
        _, got, _ = self.diff(old, new)
        flags = [x for x in got["check"] if "args." in x]
        self.assertEqual(len(flags), 1, got)
        self.has(flags, "a.py", "still works on the command line", "args.cat to args.category")
        self.has(got["breaking"], "off.py", "--cat removed")
        self.has(got["breaking"], "two.py", "--cat removed")
        self.assertEqual(len(got["breaking"]), 2, got["breaking"])

    def test_flags_moved_to_helper_file(self):
        code, got, _ = self.diff({"cli.py": 'import argparse\np = argparse.ArgumentParser()\np.add_argument("--v")\np.add_argument("--w")\n'},
                                 {"cli.py": 'import argparse\nfrom common import add\np = argparse.ArgumentParser()\nadd(p)\np.add_argument("--w")\n',
                                  "common.py": 'def add(p):\n    p.add_argument("--v")\n'})
        self.assertEqual(got["breaking"], [])

    def test_click(self):
        old = """
            import click
            @click.group()
            def cli(): pass
            @cli.command()
            @click.option("--name", "-n")
            @click.option("--loud/--quiet", default=False)
            def say_hi(name, loud): pass
            """
        _, got, _ = self.diff({"c.py": old}, {"c.py": old.replace('@click.option("--name", "-n")', '@click.option("--name", required=True)').replace("/--quiet", "")})
        self.has(got["breaking"], "cli say-hi", "spelling -n")
        self.has(got["breaking"], "--name is now required")
        self.has(got["breaking"], "--quiet")
        self.assertFalse([x for x in got["breaking"] if "parameter" in x])


def spec(props=None, required=(), params=(), extra=None):
    user = {"type": "object", "properties": props or {"id": {"type": "integer"}, "email": {"type": "string"}}}
    body = {"type": "object", "properties": {"email": {"type": "string"}, "age": {"type": "integer"}}, "required": list(required)}
    ref = {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/User"}}}}
    paths = {"/users": {"get": {"parameters": list(params), "responses": {"200": ref}},
                        "post": {"requestBody": {"content": {"application/json": {"schema": body}}}, "responses": {"200": ref}}},
             "/users/{id}": {"delete": {"responses": {"204": {}}}}}
    paths.update(extra or {})
    return {"openapi": "3.0.0", "paths": paths, "components": {"schemas": {"User": user}}}


class Specs(Base):
    def test_openapi(self):
        new = spec({"id": {"type": "string"}}, ["age"], [{"in": "query", "name": "org", "required": True}])
        del new["paths"]["/users/{id}"]
        new["paths"]["/teams"] = {"get": {}}
        code, got, data = self.diff({"openapi.json": spec()}, {"openapi.json": new})
        b = got["breaking"]
        self.has(b, "/users/{id}: path removed (DELETE)")
        self.has(b, "field 'email' removed")
        self.has(b, "field 'id' changed type from integer to string")
        self.has(b, "field 'age' is now required")
        self.has(b, "new required query parameter 'org'")
        self.has(got["added"], "/teams")
        self.assertEqual(len(b), 5, b)
        gone = next(f for f in data["findings"] if "'email' removed" in f["message"])
        line = int(gone["old"].split(":")[1])
        old = git(self.d, "show", "HEAD:openapi.json").splitlines()
        self.assertIn('"email"', old[line - 1])
        self.assertGreater(line, 40)
        self.assertTrue(gone["also"])

    def test_compatible_spec(self):
        old, new = spec(), spec({"id": {"type": "integer"}, "email": {"type": "string"}, "name": {"type": "string"}}, extra={"/new": {"get": {}}})
        new["paths"]["/users/{user_id}"] = new["paths"].pop("/users/{id}")
        code, got, _ = self.diff({"openapi.json": old}, {"openapi.json": new})
        self.assertEqual(code, 0)
        self.quiet(got)

    def test_recursive_schema(self):
        s = spec({"id": {"type": "integer"}, "boss": {"$ref": "#/components/schemas/User"}})
        n = json.loads(json.dumps(s))
        del n["components"]["schemas"]["User"]["properties"]["id"]
        _, got, _ = self.diff({"a.json": s}, {"a.json": n})
        self.has(got["breaking"], "'id' removed")

    def test_yaml_and_bad_json_are_not_success(self):
        code, got, out = self.diff({"openapi.yaml": "openapi: 3.0.0\n", "shop.py": "x: int = 1\n"}, {"openapi.yaml": "openapi: 3.1.0\n"})
        self.assertEqual(code, 2)
        self.assertIn("YAML", out["unread"][0])


class Packages(Base):
    def test_pyproject(self):
        old = '[project]\nname = "x"\nversion = "1.4.2"\nrequires-python = ">=3.8"\n[project.scripts]\nx = "x:main"\ny = "x:other"\n'
        new = '[project]\nname = "x"\nversion = "1.5.0"\nrequires-python = ">=3.10"\n[project.scripts]\nx = "x.cli:main"\n'
        _, got, data = self.diff({"pyproject.toml": old}, {"pyproject.toml": new})
        self.has(got["breaking"], "command 'y' removed")
        self.has(got["breaking"], "3.8 to 3.10")
        self.assertEqual(len(got["breaking"]), 2)
        self.assertIn("1.4.2 to 2.0.0", data["suggested"])
        self.assertIn("too small", data["suggested"])

    def test_small_toml_reader(self):
        sys.path.insert(0, str(SCRIPT.parent))
        dont, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            import apidiff
        finally:
            sys.path.pop(0)
            sys.dont_write_bytecode = dont
        d = apidiff.mini_toml('[project]\nrequires-python = ">=3.8" # c\n[project.scripts]\n"a-b" = "x:y"\n[tool.poetry.dependencies]\npython = "^3.9"\n')
        self.assertEqual(d["project"]["requires-python"], ">=3.8")
        self.assertEqual(d["project"]["scripts"], {"a-b": "x:y"})
        self.assertEqual(d["tool"]["poetry"]["dependencies"]["python"], "^3.9")

    def test_package_json(self):
        old = {"name": "p", "version": "0.3.1", "bin": {"p": "a.js", "q": "b.js"}, "exports": {".": {"import": "./a.mjs", "require": "./a.cjs"}, "./sub": "./s.js", "./x/one": "./x/one.js"}}
        new = {"name": "p", "version": "0.3.1", "bin": "a.js", "exports": {".": {"import": "./dist/a.mjs"}, "./x/*": "./x/*.js"}}
        _, got, data = self.diff({"package.json": old}, {"package.json": new})
        self.has(got["breaking"], "command 'q' removed")
        self.has(got["breaking"], "export './sub' removed")
        self.has(got["breaking"], "no longer supports 'require'")
        self.assertEqual(len(got["breaking"]), 3, got["breaking"])
        self.assertIn("0.3.1 to 0.4.0", data["suggested"])

    def test_dts(self):
        old = "// export function no(): void;\nexport declare function a(x: string): void;\nexport interface B { id: string; name: string }\nexport * from './c';\n"
        new = "export declare function a( x: string ): void\nexport interface B { id: string }\n"
        _, got, _ = self.diff({"index.d.ts": old, "c.d.ts": "export const k: number;\n"}, {"index.d.ts": new})
        self.assertEqual(len(got["breaking"]), 1, got["breaking"])
        self.has(got["breaking"], "index.d.ts k", "[approximate]")
        self.has(got["check"], "no longer has name")


class Published(Base):
    """Only what users can import from the published packages counts towards the version."""
    PROJECT = '[build-system]\nrequires = ["setuptools"]\nbuild-backend = "setuptools.build_meta"\n[project]\nname = "shop"\nversion = "1.4.0"\n'

    def scopes(self, old, new, *args):
        code, _, data = self.diff(old, new, *args)
        return code, {f["name"]: f["scope"] for f in data["findings"]}, data

    def test_developer_script_and_second_package_are_internal(self):
        old = {"pyproject.toml": self.PROJECT, "src/shop/__init__.py": "def buy(): pass\n",
               "utils/make.py": "import argparse\ndef gen(a, b): pass\np = argparse.ArgumentParser()\np.add_argument('--fast')\n",
               "fastshop/pyproject.toml": '[project]\nname = "fastshop"\nversion = "0.1"\nrequires-python = ">=3.8"\n', "fastshop/fastshop/__init__.py": "def go(a): pass\n"}
        new = {"utils/make.py": "def gen(a): pass\n", "fastshop/fastshop/__init__.py": "def go(z): pass\n",
               "fastshop/pyproject.toml": '[project]\nname = "fastshop"\nversion = "0.2"\nrequires-python = ">=3.10"\n'}
        code, got, data = self.scopes(old, new)
        self.assertEqual((code, set(got.values())), (0, {"internal"}), got)
        self.assertEqual(len(got), 5, got)
        self.assertIn("1.4.0 to 1.4.1", data["suggested"])
        code, out = self.run_tool("--old", "HEAD")
        self.assertIn("INTERNAL, NOT COUNTED", out)
        self.assertIn("name its folder: fastshop", out)
        self.assertEqual(self.run_tool("--old", "HEAD", "--strict")[0], 0)
        self.assertEqual(self.run_tool("--old", "HEAD", "fastshop")[0], 1)  # named, so it counts

    def test_real_break_still_counts_next_to_internal_ones(self):
        code, got, data = self.scopes({"pyproject.toml": self.PROJECT, "src/shop/__init__.py": "def buy(a): pass\n", "utils/x.py": "def f(): pass\n"},
                                      {"src/shop/__init__.py": "def buy(): pass\n", "utils/x.py": "y = 1\n"})
        self.assertEqual((code, got["shop.buy()"], got["utils.x.f"]), (1, "public", "internal"))
        self.assertIn("major version bump, 1.4.0 to 2.0.0", data["suggested"])

    def test_layouts(self):
        """Each way of naming the packages: shop is installed, extra is not."""
        py = lambda more: {"pyproject.toml": self.PROJECT + more}
        back = lambda name, more="": {"pyproject.toml": self.PROJECT.replace("setuptools.build_meta", name) + more}
        cases = {
            "find": py('[tool.setuptools.packages.find]\ninclude = [\n  "shop*", # ours\n]\n'),
            "inline find": py('[tool.setuptools]\npackages.find = {where = ["."], exclude = ["extra*"]}\n'),
            "list": py('[tool.setuptools]\npackages = ["shop"]\n'),
            "setup.cfg": {"setup.cfg": "[metadata]\nname = shop\n[options]\npackages = find:\n[options.packages.find]\nexclude =\n    extra\n    extra.*\n"},
            "setup.py": {"setup.py": "from setuptools import setup, find_packages\nsetup(name='shop', packages=find_packages(exclude=['extra']))\n"},
            "poetry": {"pyproject.toml": '[tool.poetry]\nname = "shop"\n[build-system]\nbuild-backend = "poetry.core.masonry.api"\n'},
            "hatch": back("hatchling.build", '[tool.hatch.build.targets.wheel]\npackages = ["shop"]\n'),
            "flit": back("flit_core.buildapi"),
        }
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        import apidiff
        for toml in {apidiff.tomllib, None}:  # None: the small reader for Python before 3.11
            with unittest.mock.patch.object(apidiff, "tomllib", toml):
                for name, files in cases.items():
                    files = {**{k: v.encode() for k, v in files.items()}, "shop/__init__.py": b"", "extra/__init__.py": b""}
                    got = apidiff.Installed(files, False)
                    self.assertEqual((got.counts("shop/__init__.py"), got.counts("extra/__init__.py")), (True, False), (name, toml))

    def test_unsure_means_counted(self):
        """Packaging that can't be read, an application that is never installed, and a repo of equal packages."""
        for name, files in {
            "computed": {"setup.py": "from setuptools import setup\nsetup(name='shop', packages=pick())\n"},
            "app": {"pyproject.toml": '[project]\nname = "shop"\nversion = "1.0"\n', "shop/__init__.py": ""},
            "only tools": {"pyproject.toml": "[tool.black]\nline-length = 90\n"},
            "siblings": {"a/pyproject.toml": self.PROJECT, "a/shop/__init__.py": "", "b/pyproject.toml": self.PROJECT.replace("shop", "other")},
        }.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as t:
                self.d = Path(t).resolve()
                code, got, _ = self.scopes({**files, "work/__init__.py": "def f(a): pass\n"}, {"work/__init__.py": "def f(): pass\n"})
                self.assertEqual((code, got), (1, {"work.f()": "public"}))

    def test_undocumented_only_softens_the_verdict(self):
        base = {"pyproject.toml": self.PROJECT, "src/shop/__init__.py": "from .core import buy\n__all__ = ('buy',)\n",
                "src/shop/core.py": "def buy(a): pass\n", "src/shop/words.py": "FORMAT_WORDS = 1\nOTHER = 2\n", "CHANGELOG.md": "Added FORMAT_WORDS\n"}
        gone = {"src/shop/words.py": "OTHER = 2\n", "pyproject.toml": self.PROJECT.replace("1.4.0", "1.4.1")}
        code, got, data = self.scopes(base, gone)
        self.assertEqual((code, got), (1, {"shop.words.FORMAT_WORDS": "undocumented"}))
        self.assertIn("ONLY IN UNDOCUMENTED NAMES", data["verdict"])
        self.assertNotIn("too small", data["suggested"])
        self.assertIn("patch version bump, 1.4.0 to 1.4.1 if undocumented", data["suggested"])
        self.assertIn("major version bump, 1.4.0 to 2.0.0", data["suggested"])
        self.write({"src/shop/core.py": "def buy(): pass\n"})  # exported through the top-level package
        code, out = self.run_tool("--old", "HEAD")
        self.assertEqual(code, 1)
        self.assertNotIn("ONLY IN", out)
        self.assertIn("too small", out)

    def test_documented_or_no_declared_interface_is_not_softened(self):
        words = {"src/shop/words.py": "FORMAT_WORDS = 1\nOTHER = 2\n", "pyproject.toml": self.PROJECT}
        for extra in ({"src/shop/__init__.py": "def buy(): pass\n", "docs/use.md": "Set `shop.words.FORMAT_WORDS`.\n"}, {"src/shop/__init__.py": ""}):
            with self.subTest(extra), tempfile.TemporaryDirectory() as t:
                self.d = Path(t).resolve()
                code, got, data = self.scopes({**words, **extra}, {"src/shop/words.py": "OTHER = 2\n"})
                self.assertEqual((code, got, data["verdict"]), (1, {"shop.words.FORMAT_WORDS": "public"}, "BREAKING CHANGES FOUND"))


class LongValues(Base):
    def change(self, old, new):
        return " ".join(self.py(f"X = {old!r}\n", f"X = {new!r}\n")[1]["check"])

    def test_the_part_that_differs_is_shown(self):
        words = " ".join(f"WORD{i}" for i in range(40))
        self.assertIn("gained 'NEW'", self.change(words, words + " NEW"))

    def test_prose_and_spacing(self):
        text = "Please check the following, then try again: " * 4
        got = self.change(text + "old end!", text + "new end!")
        self.assertIn("old end!", got)
        self.assertIn("new end!", got)
        self.assertLess(len(got), 250)

    def test_spacing_only(self):
        words = " ".join(f"WORD{i}" for i in range(40))
        self.assertIn("only spaces", self.change(words, words.replace(" ", "\n")))

    def test_long_default_and_type(self):
        a = "Dict[str, Tuple[" + ", ".join(["int"] * 20) + ", %s]]"
        _, got, _ = self.py(f"def f(x: {a % 'str'} = 1, y={list(range(50))}): pass\n", f"def f(x: {a % 'bytes'} = 1, y={list(range(49)) + [77]}): pass\n")
        self.has(got["check"], "'x'", "str]] to ", "bytes]]")
        self.has(got["check"], "'y'", "49]", "77]")


class Running(Base):
    def test_same_code_is_an_error(self):
        self.repo({"shop.py": "x = 1\n"})
        code, out = self.run_tool("--old", "HEAD")
        self.assertEqual(code, 2)
        self.assertIn("nothing was compared", out)

    def test_bad_input(self):
        self.assertEqual(self.run_tool("--old", "HEAD")[0], 2)
        self.repo({"shop.py": "def f(): pass\n"})
        for ref in ("nope", "--output=x"):
            self.assertEqual(self.run_tool(f"--old={ref}")[0], 2)
        self.assertFalse((self.d / "x").exists())

    def test_unread_file_is_never_called_none(self):
        self.repo({"shop.py": "def f(): pass\n", "b.py": "def g(): pass\n"})
        self.write({"shop.py": "def f(:\n"})
        code, out = self.run_tool("--old", "HEAD")
        self.assertEqual(code, 2)
        self.assertIn("not read: shop.py", out)
        self.assertNotIn("not read: none", out)

    def test_syntax_error_is_not_success(self):
        code, got, out = self.diff({"shop.py": "def f(): pass\n", "b.py": "def g(): pass\n"}, {"shop.py": "def f(:\n"})
        self.assertEqual(code, 2)
        self.assertEqual(got["breaking"], [])
        self.assertEqual(out["verdict"], "COULD NOT FULLY CHECK")

    def test_only_unsupported_language(self):
        code, _, out = self.diff({"main.go": "package main\n"}, {"main.go": "package other\n"})
        self.assertEqual(code, 2)
        self.assertIn("main.go" if isinstance(out, dict) else "no public interface", str(out))

    def test_project_is_never_run_or_changed(self):
        self.repo({"shop.py": "open('ran', 'w')\ndef f(): pass\n"})
        self.write({"shop.py": "open('ran', 'w')\ndef f(a=1): pass\n"})
        before = git(self.d, "status", "--porcelain")
        code, out = self.run_tool("--old", "HEAD")
        self.assertEqual(code, 0, out)
        self.assertEqual(git(self.d, "status", "--porcelain"), before)

    def test_merge_base(self):
        self.repo({"shop.py": "def f(): pass\n"})
        git(self.d, "checkout", "-qb", "work")
        self.write({"shop.py": "def f(): pass\ndef mine(): pass\n"})
        git(self.d, "commit", "-qam", "mine")
        git(self.d, "checkout", "-q", "main")
        self.write({"other.py": "def later(): pass\n"})
        git(self.d, "add", "-A")
        git(self.d, "commit", "-qm", "later")
        code, out = self.run_tool("--old", "main", "--new", "work")
        self.assertEqual(code, 1)
        self.assertIn("Use --merge-base", out)
        code, out = self.run_tool("--old", "main", "--new", "work", "--merge-base")
        self.assertEqual(code, 0, out)

    def test_expect_and_paths(self):
        self.repo({"a/x.py": "def f(): pass\ndef k(): pass\n", "b/y.py": "def g(): pass\n"})
        self.write({"a/x.py": "def k(): pass\n", "b/y.py": "def g(z=1): pass\n"})
        self.assertEqual(self.run_tool("--old", "HEAD", "b")[0], 0)
        self.assertEqual(self.run_tool("--old", "HEAD", ".", cwd=self.d / "a")[0], 1)
        code, out = self.run_tool("--old", "HEAD", "--expect", r"a\.x\.f: ")
        self.assertEqual(code, 0, out)
        self.assertIn("not read: none", out)
        self.assertIn("ACCEPTED", out)
        self.assertIn("major", out)


class Safe(Base):
    def test_pipe_closed_output_and_crash_are_not_findings(self):
        self.repo({"a.py": "def f(x): pass\n"})
        self.write({"a.py": "def f(x, y): pass\n"})
        os.mkfifo(self.d / "b.py")
        self.assertEqual(self.run_tool("--old", "HEAD")[0], 1)
        p = subprocess.Popen([sys.executable, str(SCRIPT), "--old", "HEAD"], cwd=self.d, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.stdout.close()
        self.assertEqual(p.wait(20), 2)
        fake = self.d / "bin"
        fake.mkdir()
        (fake / "git").write_text("not a program")  # starting it raises an error the script doesn't expect
        (fake / "git").chmod(0o755)
        r = subprocess.run([sys.executable, str(SCRIPT), "--old", "HEAD"], cwd=self.d, env={**os.environ, "PATH": str(fake)}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(r.returncode, 2, r.stdout)


if __name__ == "__main__":
    unittest.main()
