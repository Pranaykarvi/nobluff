import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import unittest.mock
import zipfile
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
PACK = HERE / "skills" / "upgrade-check" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE / "scripts") / "upgradecheck.py"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("upgradecheck", str(SCRIPT))
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

CORE = '''
    import warnings
    LANG = "en"

    def activate(lang):
        global LANG
        LANG = lang

    def money(value, places=2):
        if value is None:
            return "-"
        if isinstance(value, str):
            value = float(value.replace(",", ""))
        return f"{value:,.{places}f}"

    def label(text, width=10):
        return str(text)[:width]

    def pair(left, right):
        return f"{left}/{right}"

    def join(items, sep=","):
        return sep.join(map(str, items))

    class Cart:
        def __init__(self, tax):
            self.tax = tax
        def total(self, n):
            return n * (1 + self.tax)

    def gone(x):
        return x

    def never_used(x):
        return x
'''
PROJECT = {
    "requirements.txt": "numfmt==1.2.0\ntinydep==1.0\n",
    "app/__init__.py": "",
    "app/views.py": '''
        import numfmt
        from numfmt import label as lab

        def invoice(total):
            return "Total " + numfmt.money(total)

        def title(t):
            return lab(t, 5)
    ''',
    "test_app.py": '''
        import unittest
        from app.views import invoice

        class T(unittest.TestCase):
            def test_invoice(self):
                self.assertEqual(invoice(None), "Total -")
    ''',
}
TEST = "python3 -m unittest -q test_app"


def put(root, files):
    for p, text in files.items():
        f = root / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(textwrap.dedent(text) if isinstance(text, str) else json.dumps(text), encoding="utf-8")
    return root


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class Base(unittest.TestCase):
    script = None  # a copy without api-diff beside it, which is faster

    @classmethod
    def setUpClass(cls):
        t = tempfile.TemporaryDirectory()
        cls.addClassCleanup(t.cleanup)
        cls.script = Path(shutil.copy(str(SCRIPT), t.name))

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()

    def lib(self, name, version, core=CORE, python=">=3.8", deps=(), extra=None):
        return put(self.d / name, {
            "pyproject.toml": f'[project]\nname = "numfmt"\nversion = "{version}"\nrequires-python = "{python}"\ndependencies = {json.dumps(list(deps))}\n',
            "numfmt/__init__.py": "from .core import *\n", "numfmt/core.py": core, **(extra or {})})

    def project(self, **files):
        return put(self.d / "project", {**PROJECT, **files})

    def check(self, *args, package="numfmt", project="project", old="old", new="new", script=None):
        r = subprocess.run([sys.executable, str(script or self.script), package, "--project", str(self.d / project), "--old", str(old), "--new", str(new), *args],
                           cwd=str(self.d), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return r.returncode, r.stdout.decode("utf-8") + r.stderr.decode("utf-8")

    def titles(self, data, level):
        return " | ".join(f["title"] for f in data["findings"] if f["level"] == level)


class PythonPackage(Base):
    def test_finds_a_none_crash_and_a_number_100_times_too_large_in_one_language(self):
        put(self.project(), {"app/lang.py": "import numfmt\n\ndef use(code):\n    numfmt.activate(code)\n"})
        locale = {f"numfmt/locale/{x}/LC_MESSAGES/n.po": "" for x in ("de_DE", "fr_FR")}
        self.lib("old", "1.2.0", extra={**locale, "CHANGELOG.md": "# 1.2.0\nFirst\n"})
        bad = CORE.replace('        return "-"', '        raise TypeError("no value")').replace(
            'float(value.replace(",", ""))', 'float(value.replace(",", "") if LANG != "de_DE" else value.replace(".", "").replace(",", ""))')
        self.lib("new", "1.3.0", bad, extra={**locale, "CHANGELOG.md": "# 1.3.0\nFaster\n# 1.2.0\nFirst\n"})
        before = snapshot(self.d / "project")
        code, out = self.check("--test", TEST)
        self.assertEqual(code, 1, out)
        self.assertIn("numfmt.money now raises TypeError", out)
        self.assertIn("numfmt.money(None)", out)
        self.assertIn("100 times too large", out)
        self.assertIn("languages: de_DE\n", out.split("100 times too large")[1].split("used at")[0])
        self.assertIn("app/views.py:6", out)
        self.assertIn("'money' does not appear in the new part of CHANGELOG.md", out)
        self.assertIn("tests pass on the old version, fail on the new", out)
        self.assertEqual(before, snapshot(self.d / "project"))

    def test_clean_upgrade_with_an_unused_break_is_only_a_footnote(self):
        self.project()
        self.lib("old", "1.2.0")
        cut = CORE[:CORE.index("    def never_used")]
        self.lib("new", "1.3.0", cut + "    def extra():\n        return 1\n")
        code, out = self.check("--test", TEST, script=SCRIPT)
        self.assertEqual(code, 0, out)
        self.assertIn("NO PROBLEM FOUND", out)
        self.assertIn("pass on both versions", out)
        self.assertNotIn("BROKEN", out)
        if (SCRIPT.parent.parent.parent / "api-diff/scripts/apidiff.py").exists():
            self.assertIn("in names this project does not use: numfmt.never_used", out)

    def test_calls_are_checked_as_the_project_makes_them(self):
        self.project(**{"app/more.py": '''
            import numfmt as n
            from numfmt.core import Cart

            basket = Cart(0.2)

            def a(rows):
                return n.pair(1, 2), n.join(rows), n.gone(3), basket.total(5)

            def b(numfmt, n):
                return n.nothing(1), numfmt.nothing(2)
        '''})
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE.replace("def pair(left, right)", "def pair(right, left)").replace("def label(text, width=10)", "def label(text)")
                 .replace("[:width]", "[:10]").replace('sep=","', 'sep=";"').replace("def total(self, n)", "def total(self, n, currency)").replace("def gone", "def renamed"))
        code, out = self.check("--json", script=SCRIPT)
        d = json.JSONDecoder().raw_decode(out)[0]
        self.assertEqual(code, 1)
        broken = self.titles(d, "broken")
        for part in ("numfmt.gone is gone", "numfmt.label: this call no longer fits", "numfmt.core.Cart().total: this call no longer fits"):
            self.assertIn(part, broken)
        self.assertIn("argument 1 was 'left' and is now 'right'", self.titles(d, "check"))
        self.assertIn("default of 'sep' changed", self.titles(d, "check"))
        self.assertNotIn("nothing", json.dumps(d["uses"]))

    def test_new_optional_parameter_is_not_a_break(self):
        self.project()
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE.replace("def label(text, width=10)", "def label(text, width=10, *, end='')"))
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertNotIn("CHECK THIS", out)

    def test_dependencies_python_version_and_deprecation(self):
        self.project()
        self.lib("old", "1.2.0", deps=["tinydep>=1", "other"])
        old_way = CORE.replace("        return str(text)[:width]", '        warnings.warn("label is going away", DeprecationWarning)\n        return str(text)[:width]')
        self.lib("new", "1.3.0", old_way, python=">=3.99", deps=["tinydep>=2", "other", "brandnew>=3; python_version > '3'"])
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("needs Python 3.99 or later", out)
        self.assertIn("needs tinydep >=2, but the project pins 1.0", out)
        self.assertIn("requirements.txt:2", out)
        self.assertIn("new dependency: brandnew", out)
        self.assertIn("NEWLY DEPRECATED", out)
        self.assertIn("label", out.split("NEWLY DEPRECATED")[1])

    def test_wheel_sdist_and_git_tag(self):
        self.project()
        w = self.d / "numfmt-1.2.0-py3-none-any.whl"
        with zipfile.ZipFile(str(w), "w") as z:
            z.writestr("numfmt/__init__.py", textwrap.dedent(CORE))
            z.writestr("numfmt-1.2.0.dist-info/METADATA", "Name: numfmt\nVersion: 1.2.0\n\nReadme\nVersion: 9\n")
            z.writestr("numfmt-1.2.0.dist-info/RECORD", "")
        repo = put(self.d / "repo", {"src/numfmt/__init__.py": CORE, "setup.py": "raise SystemExit('must not run')\n"})
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "a"], ["tag", "v1.3.0"]):
            subprocess.run([*git, *args], cwd=str(repo), check=True)
        code, out = self.check(old=w, new=f"git:{repo}@v1.3.0")
        self.assertEqual(code, 0, out)
        self.assertIn("numfmt 1.2.0 to", out)
        s = self.d / "numfmt-1.3.0.tar.gz"
        with tarfile.open(str(s), "w:gz") as t:
            for name, text in (("numfmt/__init__.py", CORE.replace('"-"', '"n/a"')), ("PKG-INFO", "Name: numfmt\nVersion: 1.3.0\n")):
                i = tarfile.TarInfo("numfmt-1.3.0/" + name)
                data = textwrap.dedent(text).encode()
                i.size = len(data)
                t.addfile(i, io.BytesIO(data))
        code, out = self.check(old=w, new=s)
        self.assertEqual(code, 1, out)
        self.assertIn('new: "n/a"', out)

    def test_cases_file_can_be_written_edited_and_accepted(self):
        self.project()
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE.replace('"-"', '"n/a"'))
        code, out = self.check("--write-cases", "cases.py")
        self.assertEqual(code, 0, out)
        text = (self.d / "cases.py").read_text()
        self.assertIn("check('app/views.py:6', 'numfmt.money', args(ANY))", text)
        self.assertEqual(self.check("--write-cases", "cases.py")[0], 2)
        put(self.d, {"mine.py": '''
            import json
            from app.views import invoice
            for v in (None, 5):
                print(json.dumps({"case": f"invoice {v}", "out": invoice(v)}))
        '''})
        code, out = self.check("--cases", "mine.py")
        self.assertEqual(code, 1, out)
        self.assertIn('old: "Total -"', out)
        code, out = self.check("--cases", "mine.py", "--expect", "invoice None")
        self.assertEqual(code, 0, out)
        self.assertIn("ACCEPTED (1)", out)

    def test_tests_that_never_load_the_package_prove_nothing(self):
        self.project(**{"app/views.py": "import numfmt\n\ndef post(x):\n    return numfmt.send_mail(x)\n"})
        self.lib("old", "1.2.0", CORE + "\n    def send_mail(x):\n        return x\n")
        self.lib("new", "1.3.0", CORE + "\n    def send_mail(x):\n        return x + x\n")
        code, out = self.check("--test", "true")
        self.assertEqual(code, 2, out)
        self.assertIn("were not seen loading the package", out)
        self.assertIn("'send' may write, send or start something", out)

    def test_new_version_that_hangs_is_reported(self):
        self.project()
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE.replace('            return "-"', '            import os, signal; os.kill(os.getpid(), signal.SIGSTOP)'))
        code, out = self.check("--timeout", "2")
        self.assertEqual(code, 1, out)
        self.assertIn("did not finish the cases", out)

    def test_random_results_are_not_reported_as_changes(self):
        self.project()
        noisy = CORE.replace("return str(text)[:width]", "import random; return random.random()")
        self.lib("old", "1.2.0", noisy)
        self.lib("new", "1.3.0", noisy + "\n    X = 1\n")
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("change between runs of the old version", out)


    def test_wrappers_run_only_the_values_given(self):
        self.project()
        locale = {f"numfmt/locale/{x}/LC_MESSAGES/n.mo": "" for x in ("de_DE", "fr_FR")}
        self.lib("old", "1.2.0", extra=locale)
        self.lib("new", "1.3.0", CORE.replace('"-"', '"n/a"'), extra=locale)
        put(self.d / "project", {"app/lang.py": "import numfmt\n\ndef use(code):\n    numfmt.activate(code)\n"})
        self.check("--write-cases", "cases.py")
        f = self.d / "cases.py"
        head, tail = f.read_text().split("language('numfmt.activate'")
        self.assertIn("exact(", head)
        setter = "language('numfmt.activate', args(LANG))\n"
        f.write_text(head + setter + "exact('form', 'app.views.invoice', args(None))\nexact('form', 'numfmt.money', args(5))\ncheck('form', 'app.views.invoice', args(7))\ngo()\n")
        code, out = self.check("--cases", "cases.py")
        self.assertEqual(code, 1, out)
        self.assertIn("cases compared: 3,", out)
        self.assertIn("Only the inputs in your cases file were compared.", out)
        self.assertIn("this exact input is in your cases file", out)
        self.assertNotIn("the project makes this call", out)
        f.write_text(head + setter + "exact('form', 'app.views.invoice', args(None))\ncheck('form', 'numfmt.money', args(ANY))\ngo()\n")
        code, out = self.check("--cases", "cases.py")
        self.assertIn("1 exact input(s) from your cases file, and ", out)
        self.assertNotIn("Only the inputs", out)
        f.write_text(head + "exact('form', 'numfmt.money', args(ANY))\ngo()\n")
        self.assertIn("exact() needs real values", self.check("--cases", "cases.py")[1])

    def test_likely_inputs_come_first_and_hidden_ones_are_counted(self):
        self.project(**{"app/views.py": PROJECT["app/views.py"] + "\n        def fixed():\n            return numfmt.join('ab')\n"})
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE.replace("        if value is None:\n            return \"-\"", "        if value is None or value != value or value == '' or value == 0:\n            raise TypeError('no')")
                 .replace("return str(text)[:width]", "return repr(text)[:width] + '!'").replace("return sep.join(map(str, items))", "return sep.join(map(str, items)) + '.'"),
                 extra={"CHANGELOG.md": "# 1.3.0\n- Fixed a typo in the docs of money\n"})
        self.lib("old", "1.2.0", CORE.replace("if value is None:", "if value is None or value == '':"))
        code, out = self.check()
        self.assertEqual(code, 1, out)
        first = out.split("DIFFERENT RESULTS")[1].splitlines()[1]
        self.assertIn("numfmt.join", first)
        self.assertIn("the project makes this call as written, at app/views.py:12", out)
        money = out.split("numfmt.money now raises TypeError")[1].splitlines()
        self.assertEqual(money[1].strip(), "numfmt.money(None)")
        self.assertIn("similar: numfmt.money(''), numfmt.money(0)", "\n".join(money[:6]))
        self.assertIn("mentions 'money', which may be about something else", out)
        self.assertIn("line 2: - Fixed a typo in the docs of money", out)
        self.assertIn("HIDDEN (run again with --all", out)
        self.assertIn("more kinds of difference in numfmt.label", out)
        code, full = self.check("--all")
        self.assertNotIn("HIDDEN", full)
        self.assertGreater(full.count("numfmt.label gives a different result"), out.count("numfmt.label gives a different result"))

    def test_a_corrected_number_is_not_called_too_large(self):
        self.project()
        wrong = CORE.replace('float(value.replace(",", ""))', 'float(value.replace(",", "")) / 100')
        self.lib("old", "1.2.0", wrong)
        self.lib("new", "1.3.0")
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn("the new one matches the input, so the old one looks wrong", out)
        self.assertNotIn("times too large", out)

    def test_source_that_is_not_built(self):
        self.project(**{"app/lang.py": "import numfmt\n\ndef use(code):\n    numfmt.activate(code)\n"})
        conf = '[project]\nname = "numfmt"\ndynamic = ["version"]\n[tool.hatch.build.hooks.vcs]\nversion-file = "numfmt/_version.py"\n'
        for tag in ("raw", "raw2"):
            self.lib(tag, "1", "    from ._version import v\n" + CORE + f"\n    TAG = '{tag}'\n", extra={"pyproject.toml": conf, "numfmt/locale/de/LC_MESSAGES/n.po": ""})
        code, out = self.check(old="raw", new="raw2")
        self.assertEqual(code, 2, out)
        self.assertIn("isn't built: it needs module numfmt._version", out)
        self.assertIn("--fetch", out)
        self.assertNotIn("not found in the old version", out)
        self.lib("old", "1.2.0")
        code, out = self.check(new="raw")
        self.assertEqual(code, 2, out)
        self.assertIn("isn't built", out)
        self.assertNotIn("is gone", out)
        self.assertIn("no cases or tests were run on it", out)
        for tag in ("raw", "raw2"):
            put(self.d / tag, {"numfmt/_version.py": "v = 1\n"})
        code, out = self.check(old="raw", new="raw2")
        self.assertEqual(code, 2, out)
        self.assertIn("compiled translations (1 .po file(s) with no .mo)", out)
        self.assertIn("Every language may fall back to English", out)


class BadInput(Base):
    def test_everything_that_cannot_be_checked_exits_2(self):
        self.project()
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE + "\n    X = 1\n")
        self.lib("broken", "1.1.0", "import not_there_at_all\n")
        put(self.d / "empty", {"a.py": "import json\n"})
        with zipfile.ZipFile(str(self.d / "evil.zip"), "w") as z:
            z.writestr("../evil.py", "x = 1")
        for want, kw in (("--fetch", {"new": "1.3.0"}), ("same files", {"new": "old"}), ("no such file", {"new": "nope"}),
                         ("does not import or run", {"project": "empty"}), ("not a package name", {"package": "bad;name"}),
                         ("unsafe path", {"new": "evil.zip"}), ("needs not_there_at_all, which is not here", {"old": "broken"}), ("holds numfmt, not other", {"package": "other"})):
            code, out = self.check(**kw)
            self.assertEqual(code, 2, out)
            self.assertIn(want, out)
        self.assertFalse((self.d / "evil.py").exists())

    def test_new_version_missing_a_dependency_is_not_called_broken(self):
        self.project()
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", "    import not_there_at_all\n" + CORE, deps=["not-there-at-all"])
        code, out = self.check()
        self.assertEqual(code, 2, out)
        self.assertIn("COULD NOT FULLY CHECK", out)
        self.assertNotIn("DIFFERENT RESULTS", out)
        put(self.d / "extra", {"not_there_at_all.py": ""})
        code, out = self.check("--deps", "extra")
        self.assertEqual(code, 0, out)


    def test_a_crash_of_the_tool_exits_2(self):
        s = self.d / "crash.py"
        s.write_text(SCRIPT.read_text(encoding="utf-8").replace("def main():\n", "def main():\n    {}['x']\n", 1), encoding="utf-8")
        code, out = self.check(script=s)
        self.assertEqual(code, 2, out)
        self.assertIn("crashed, so nothing was checked", out)


class Parts(unittest.TestCase):
    def test_npm_ranges(self):
        for v, want, ok in (("1.2.3", "^1.0.0", True), ("0.3.0", "^0.2.1", False), ("1.3.0", "~1.2", False), ("1.9.0", "1.x", True), ("2.0.0", ">=1 <2 || >=3", False),
                            ("18.2.0", "^17 || ^18", True), ("5.0.0", "*", True), ("0.0.4", "^0.0.3", False), ("1.0.0", "1.0.0 - 2.0.0", None), ("1.0.0-rc.1", "^1", None)):
            self.assertIs(tool.npm_fits(v, want), ok, (v, want))

    def test_ranges(self):
        self.assertEqual(tool.floor(">=3.8,!=3.9.1"), (3, 8))
        self.assertEqual(tool.floor("^18.0.0 || >=20", True), (18,))
        self.assertIsNone(tool.floor("<4"))
        self.assertTrue(tool.fits("2.10", "~=2.2"))
        self.assertFalse(tool.fits("3.0", "~=2.2"))
        self.assertFalse(tool.fits("1.0", ">=1,!=1.0.*"))

    def test_size_is_judged_against_the_input(self):
        self.assertTrue(tool.same_size("1,234.50", ["1234.5"]))
        self.assertTrue(tool.same_size("1.234", ["1234"]))
        self.assertFalse(tool.same_size("123,450.00", ["1234.5"]))

    def test_numbers_in_text(self):
        for text, want in (("1,234.50", 1234.5), ("1.234,5", 1234.5), ("1.234.567", 1234567), ("$1,234", 1234), ("1/2", None), (True, None)):
            self.assertEqual(tool.number(text), want, text)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class NpmPackage(Base):
    V1 = '''
        const dep = require('dep');
        exports.money = (v, o = {}) => '$' + Number(v).toFixed(o.digits ?? 2);
        exports.Cart = class { constructor(t) { this.t = t; } total(n) { return this.t * n; } };
        exports.gone = () => 1;
        exports.unused = () => 1;
    '''

    def npm(self, name, version, code, **more):
        return put(self.d / name, {"package.json": {"name": "@acme/fmt", "version": version, "main": "index.js", "dependencies": {"dep": "1"}, **more}, "index.js": code})

    def app(self, code):
        return put(self.d / "project", {"package.json": {"name": "p", "dependencies": {"@acme/fmt": "^1.0.0"}}, "src/a.ts": code,
                                        "node_modules/dep/package.json": {"name": "dep", "version": "1.0.0"}, "node_modules/dep/index.js": "module.exports = 1",
                                        "t.js": "const { money } = require('@acme/fmt'); if (money(null) !== '$0.00') process.exit(1)"})

    def test_breaks_and_changed_results(self):
        self.app('''
            import { money as m, Cart, gone, type Opts } from '@acme/fmt';
            // m('in a comment')
            const cart = new Cart(5);
            export const row = (x: string) => `<b>${m(x, { digits: 1 })}</b>` + cart.total(3) + gone();
        ''')
        self.npm("old", "1.0.0", self.V1)
        self.npm("new", "1.1.0", "".join(x for x in self.V1.splitlines(True) if "gone" not in x and "unused" not in x).replace("(v, o = {}) =>", "(v, o = {}) => v === null ? null.x :"),
                 engines={"node": ">=14"}, scripts={"postinstall": "node x.js"})
        code, out = self.check("--test", "node t.js", package="@acme/fmt", script=SCRIPT)
        self.assertEqual(code, 1, out)
        for part in ("@acme/fmt.gone is gone", "@acme/fmt.money now raises TypeError", "money(null)", "src/a.ts:5", "new postinstall script",
                     "needs Node 14", "fail on the new"):
            self.assertIn(part, out)
        self.assertNotIn("Cart() raises", out)
        self.assertNotIn("not really tested", out)

    def test_clean_upgrade(self):
        self.app("import * as F from '@acme/fmt';\nexport const a = (x) => F.money(x);\n")
        self.npm("old", "1.0.0", self.V1)
        t = self.d / "fmt-1.1.0.tgz"
        self.npm("package", "1.1.0", self.V1 + "exports.more = 1;\n")
        with tarfile.open(str(t), "w:gz") as z:
            z.add(str(self.d / "package"), "package")
        code, out = self.check("--test", "node t.js", package="@acme/fmt", new=t)
        self.assertEqual(code, 0, out)
        self.assertIn("pass on both versions", out)

    def test_fetched_versions_get_their_own_dependencies(self):
        self.app("import { hi } from '@acme/fmt';\nexport const a = (x) => hi(x);\n")
        put(self.d / "project", {"t.js": "require('@acme/fmt')"})
        shelf = self.d / "registry"
        code = "const c = require('c'); exports.hi = x => require('b') + c + x;"
        for v in ("1.0.0", "1.1.0"):
            put(shelf / f"fmt@{v}", {"package.json": {"name": "@acme/fmt", "version": v, "main": "i.js", "dependencies": {"b": "^1.0.0", "c": "^2.0.0"},
                                                     "scripts": {"postinstall": "exit 9"}}, "i.js": code + f"// {v}"})
        put(shelf / "b@^1.0.0", {"package.json": {"name": "b", "version": "1.5.0", "main": "i.js", "dependencies": {"c": "^1.0.0"}}, "i.js": "module.exports = 'b' + require('c')"})
        for want, v in (("^1.0.0", "1.1.1"), ("^2.0.0", "2.2.2")):
            put(shelf / f"c@{want}", {"package.json": {"name": "c", "version": v, "main": "i.js"}, "i.js": f"module.exports = '{v}'"})
        fake = put(self.d / "bin", {"npm": f'''
            #!{sys.executable}
            import json, pathlib, sys, tarfile
            assert sys.argv[1] == "pack" and "--ignore-scripts" in sys.argv
            to, rows = pathlib.Path(sys.argv[sys.argv.index("--pack-destination") + 1]), []
            for spec in [x for x in sys.argv[2:sys.argv.index("--ignore-scripts")]]:
                src = pathlib.Path({str(shelf)!r}) / spec.split("/")[-1]
                d = json.loads((src / "package.json").read_text())
                f = to / (d["name"].replace("@", "").replace("/", "-") + "-" + d["version"] + ".tgz")
                with tarfile.open(str(f), "w:gz") as t: t.add(str(src), "package")
                rows.append({{"filename": f.name}})
            if "--json" in sys.argv: print(json.dumps(rows))
        '''}) / "npm"
        fake.write_text(fake.read_text().lstrip())
        fake.chmod(0o755)
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"}):
            code, out = self.check("--fetch", "--test", "node t.js", package="@acme/fmt", old="1.0.0", new="1.1.0")
        self.assertEqual(code, 0, out)
        self.assertIn("3 for 1.0.0, 3 for 1.1.0", out)
        self.assertIn("pass on both versions", out)
        code, out = self.check("--test", "node t.js", package="@acme/fmt", old=shelf / "fmt@1.0.0", new=shelf / "fmt@1.1.0")
        self.assertEqual(code, 2, out)
        self.assertIn("the old version needs b, c, which is not here", out)
        self.assertIn("--deps DIR", out)
        self.assertNotIn("fail on the old version already", out)

    def test_subclass_types_endless_loop_and_exit(self):
        self.app("import { Command, spin, quit, id } from '@acme/fmt';\nclass My extends Command {}\nspin(3); quit(1); id(4); new My();\n")
        code = """
            export class Command { run() { return 1; } }
            export const spin = n => { let i = 0; while (i < n) i += n > 1e9 ? 0 : 1; return i; };
            export const quit = n => { console.log('bye'); process.exit(n); };
            export const id = n => 'x'.repeat(Math.min(n, 50)).replace(/x/g, () => 'abcdefghij'[Math.floor(Math.random() * 10)]);
        """
        dts = "export class Command { run(): number }\nexport function id(n: number): string;\n"
        self.npm("old", "1.0.0", code, type="module", types="index.d.ts")
        self.npm("new", "1.1.0", code.replace("Math.min(n, 50)", "Math.min(n, 50) + 1"), type="module", types="index.d.ts")
        put(self.d / "old", {"index.d.ts": dts})
        put(self.d / "new", {"index.d.ts": dts.replace("n: number", "n: bigint").replace("run()", "go()")})
        put(self.d / "project", {"t.mjs": "import '@acme/fmt';"})
        code, out = self.check("--test", "node t.mjs", package="@acme/fmt", script=SCRIPT)
        self.assertEqual(code, 1, out)
        self.assertIn('old: "text of length 4"', out)
        self.assertNotIn("cases stopped", out)
        self.assertNotIn("not seen loading", out)
        self.assertIn("id: [approximate] declaration changed", out)

    def test_types_only_package(self):
        self.app("import type { Keep, Gone } from '@acme/fmt';\nexport type A = Keep | Gone;\n")
        for name, text in (("old", "export type Keep = 1;\nexport type Gone = 2;\n"), ("new", "export type Keep = 1;\n")):
            put(self.d / name, {"package.json": {"name": "@acme/fmt", "version": "1.0.0" if name == "old" else "1.1.0", "types": "index.d.ts"}, "index.d.ts": text})
        code, out = self.check(package="@acme/fmt", script=SCRIPT)
        self.assertEqual(code, 1, out)
        self.assertIn("Gone: [approximate] export removed", out)
        self.assertIn("ships only types", out)

    def test_exact_wrapper_case(self):
        self.app("import { money } from '@acme/fmt';\nexport const a = (x) => money(x);\n")
        put(self.d / "project", {"src/row.cjs": "const { money } = require('@acme/fmt'); exports.row = x => 'Total ' + money(x);"})
        self.npm("old", "1.0.0", self.V1)
        self.npm("new", "1.1.0", self.V1.replace("Number(v)", "Number(v ?? 1)"))
        self.check("--write-cases", "cases.mjs", package="@acme/fmt")
        f = self.d / "cases.mjs"
        text = f.read_text()
        at = text.index("check('src/")
        end = text.index("process.on('unhandledRejection'")
        f.write_text(text[:at] + "exact('page', './src/row.cjs|import|row', args(null));\n" + text[end:])
        code, out = self.check("--cases", "cases.mjs", package="@acme/fmt")
        self.assertEqual(code, 1, out)
        self.assertIn('old: "Total $0.00"', out)
        self.assertIn("cases compared: 1,", out)


    def test_es_module_subpath_removed_from_exports(self):
        self.app("import fmt, { fmtDate } from '@acme/fmt/date';\nexport const a = fmt('5') + fmtDate(1).trim();\n")
        code = {"d.js": "export default x => 'v' + x; export const fmtDate = x => ' ' + x;"}
        for name, exports in (("old", {".": "./index.js", "./date": "./d.js"}), ("new", {".": "./index.js"})):
            put(self.npm(name, "1.0.0" if name == "old" else "1.1.0", "export const a = 1;", type="module", exports=exports), code)
        code, out = self.check(package="@acme/fmt", script=SCRIPT)
        self.assertEqual(code, 1, out)
        self.assertIn("@acme/fmt/date.fmtDate is gone", out)
        self.assertIn("ERR_PACKAGE_PATH_NOT_EXPORTED", out)


class Safe(Base):
    def test_command_that_ran_no_tests_is_not_a_pass(self):
        self.project()
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE + "\n    EXTRA = 1\n")
        code, out = self.check("--test", "python3 -c 'import numfmt'; echo Ran 0 tests in 0.000s")
        self.assertIn("ran no tests on the old and new version", out)
        self.assertNotIn("Tests: pass", out)
        self.assertEqual(code, 2, out)

    def test_copies_cannot_reach_out_and_secrets_stay_behind(self):
        far = self.d / "far"
        far.mkdir()
        probe = ("import os, pathlib\ntry: pathlib.Path('data/hit').write_text('x')\nexcept OSError: pass\npathlib.Path('near/made').write_text('x')\n"
                 "assert not os.path.exists('.env')\nassert sorted(k for k in os.environ if k.startswith('AA_')) == ['AA_KEEP_TOKEN', 'AA_PLAIN', 'AA_SET_KEY']\n")
        p = self.project(**{"real/in.txt": "kept", ".env": "SHOP_TOKEN=from-file", "probe.py": probe})
        (p / "data").symlink_to(far)
        (p / "near").symlink_to(p / "real")
        os.mkfifo(p / "pipe")
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE.replace("def never_used(x)", "def never_used(y)").replace("return x\n", "return x\n", 1))
        given = {"AA_API_KEY": "hush-1", "AA_URL": "postgres://u:hush-2@db/x", "AA_KEEP_TOKEN": "a", "AA_PLAIN": "b"}
        with unittest.mock.patch.dict(os.environ, given):
            code, out = self.check("--test", "python3 probe.py && " + TEST, "--show-env", "--keep-env", "AA_KEEP_TOKEN", "--env", "AA_SET_KEY=c")
        self.assertIn("Tests: pass on both versions", out)
        self.assertEqual((list(far.iterdir()), [x.name for x in (p / "real").iterdir()]), ([], ["in.txt"]))
        self.assertIn("Left out 1 link that points outside the project: data", out)
        self.assertIn("Left out files that may hold secrets: .env (", out)
        self.assertRegex(out, r"Not passed to the code being run: .*AA_API_KEY.*AA_URL")
        self.assertNotIn("hush", out)
        (p / ".nobluff").symlink_to(far)
        code, out = self.check("--write-cases", str(p / ".nobluff" / "c.py"))
        self.assertEqual((code, list(far.iterdir())), (2, []), out)
        with open(p / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        code, out = self.check()
        self.assertEqual(code, 2)
        self.assertRegex(out, r"GB.*huge\.bin.*--big")

    def test_failure_that_names_a_left_out_variable_is_not_called_broken(self):
        self.project(**{"t.py": "import os\nimport numfmt\nif hasattr(numfmt, 'EXTRA'): os.environ['AA_PAY_KEY']\n"})
        self.lib("old", "1.2.0")
        self.lib("new", "1.3.0", CORE + "\n    EXTRA = 1\n")
        with unittest.mock.patch.dict(os.environ, {"AA_PAY_KEY": "hush"}):
            code, out = self.check("--test", "python3 t.py")
        self.assertEqual(code, 2, out)
        self.assertIn("--env AA_PAY_KEY=test", out)
        self.assertNotIn("PROBLEMS FOUND", out)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_workspace_package_is_the_copy_not_the_live_code(self):
        p = put(self.d / "project", {"package.json": {"name": "app", "dependencies": {"fmt": "1.0.0"}}, "index.js": "const f = require('fmt'); f.go(1);\n",
                                     "packages/own/package.json": {"name": "own", "version": "1.0.0"}, "packages/own/index.js": "module.exports = __dirname;\n",
                                     "t.js": "require('fmt'); const d = require('own'); require('fs').writeFileSync(d + '/made', 'x');\n"})
        (p / "node_modules").mkdir()
        (p / "node_modules" / "own").symlink_to("../packages/own")
        for n, word in (("old", "a"), ("new", "b")):
            put(self.d / n, {"package.json": {"name": "fmt", "version": "1.0.0" if n == "old" else "1.1.0", "main": "i.js"}, "i.js": f"exports.go = (x) => x; exports.{word} = 1;\n"})
        code, out = self.check("--test", "node t.js", package="fmt")
        self.assertIn("pass on both versions", out)
        self.assertFalse((p / "packages" / "own" / "made").exists())


if __name__ == "__main__":
    unittest.main()
