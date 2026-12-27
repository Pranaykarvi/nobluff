import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
SCRIPT = HERE / "skills" / "docs-check" / "scripts" / "docs_check.py"
if not SCRIPT.exists():
    SCRIPT = HERE / "scripts" / "docs_check.py"

BASE = {
    "pyproject.toml": '[project]\nname = "shopkit"\n\n[project.scripts]\nshopkit = "shopkit.cli:main"\n',
    "src/shopkit/__init__.py": "from .core import Cart, price\nfrom . import util\n",
    "src/shopkit/core.py": "import os\nTAX = os.environ.get('SHOPKIT_TAX', '0')\n\ndef price(qty, unit=5, *, discount=0):\n    return qty * unit - discount\n\n\n"
                           "class Cart:\n    def __init__(self, owner):\n        self.owner = owner\n",
    "src/shopkit/util.py": "def slugify(text):\n    return text.lower()\n",
    "src/shopkit/cli.py": "import argparse\n\ndef main():\n    p = argparse.ArgumentParser()\n    p.add_argument('--unit', type=int, default=5)\n    p.add_argument('qty', type=int)\n"
                          "    a = p.parse_args()\n    from .core import price\n    print(price(a.qty, a.unit))\n",
    "package.json": json.dumps({"name": "shopkit", "main": "index.js", "scripts": {"build": "x", "test:unit": "x"}}),
    "index.js": "exports.total = (a) => a.reduce((x, y) => x + y, 0)\n",
    "Makefile": "VERSION := 1\ntest: build\n\tpytest\nbuild:\n\techo\n",
    "docs/guide.md": "# Guide\n\n## Set up & go\n",
}


def block(lang, text):
    return f"```{lang}\n{text}\n```\n"


class DocsCheck(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve() / "shopkit"
        self.addCleanup(shutil.rmtree, self.root.parent, True)
        for name, text in BASE.items():
            self.write(name, text)

    def write(self, name, text):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def git(self, *a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=self.root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def commit(self):
        if not (self.root / ".git").exists():
            self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "x")

    def call(self, *args, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", **(env or {})})

    def check(self, readme, *args, code=None, env=None):
        self.write("README.md", readme)
        r = self.call("--json", *args, env=env)
        self.assertIn(r.returncode, (0, 1, 2) if code == 2 else (0, 1), r.stderr)
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout)
        self.said = r.stderr
        return json.loads(r.stdout)

    def lines(self, rows):
        return [x["line"] for x in rows]

    def clean(self, d):
        self.assertEqual((d["wrong"], d["check"]), ([], []))

    # catches

    def test_links_and_anchors(self):
        d = self.check("# Top\n\n[a](docs/guide.md)\n[b](docs/gone.md)\n[c](docs/guide.md#set-up--go)\n[d](docs/guide.md#nope)\n[e](#top)\n[f](#missing-part)\n[g](DOCS/guide.md)\n", code=1)
        self.assertEqual(self.lines(d["wrong"]), [4, 6, 8, 9])

    def test_script_names(self):
        d = self.check("# X\n\n## Development\n\n" + block("bash", "npm run build\nnpm run biuld\nmake test\nmake tset"), code=1)
        self.assertEqual(self.lines(d["wrong"]), [7, 9])
        self.assertIn("did you mean build?", d["wrong"][0]["message"])

    def test_command_options(self):
        d = self.check(block("console", "$ shopkit 3 --unit 2\n6\n$ shopkit 3 --units 2\n$ shopkit --help"), code=1)
        self.assertEqual(self.lines(d["wrong"]), [4])

    def test_python_names_and_signatures(self):
        d = self.check(block("python", "import shopkit\nfrom shopkit import Cart, checkout\nshopkit.price(2, discount=1)\nshopkit.price(2, discont=1)\nshopkit.util.slugfy('A')\nCart()"), code=1)
        self.assertEqual(self.lines(d["wrong"]), [3, 5, 6, 7])

    def test_missing_file_in_command(self):
        self.write("scripts/seed.py", "print(1)\n")
        d = self.check(block("bash", "python scripts/seed.py\npython scripts/sed.py\ncp .env.example .env"), code=1)
        self.assertEqual(self.lines(d["wrong"]), [3, 4])

    def test_git_history_turns_doubt_into_wrong(self):
        self.write("scripts/old.sh", "echo $SHOPKIT_REGION\n")
        self.commit()
        (self.root / "scripts/old.sh").unlink()
        self.commit()
        d = self.check("## Environment\n\nSet `SHOPKIT_TAX`.\nSet `SHOPKIT_REGION`.\nSee `scripts/old.sh`.\n", code=1)
        self.assertEqual(self.lines(d["wrong"]), [4, 5])
        self.assertIn("deleted in", d["wrong"][1]["message"])

    # false alarms

    def test_clean_project(self):
        d = self.check("# Shop\n\nSee [guide](docs/guide.md) and `src/shopkit/core.py`.\n\n" + block("python", "from shopkit import price\nprice(2)")
                       + block("bash", "npm run build\nmake test\nshopkit 3 --unit 2"), code=0)
        self.clean(d)
        self.assertGreater(d["checked"], 5)

    def test_placeholders_and_example_paths(self):
        d = self.check("# X\n\nEdit `path/to/config.yml`, `your-app/main.py`, `and/or`, `application/json`, `src/<name>/x.py`.\n"
                       "Create `docs/plugins.md`.\nWrites `docs/report.html` when done.\n[x](<path>) [y](...) [z](https://example.com/a)\n`[no](nope.md)`\n<!-- [no](nope.md) -->\n"
                       + block("bash", "shopkit <qty> [--unit N] ...\npython your_script.py\nmake <target>\nexport AWS_REGION=x")
                       + block("python", "from shopkit import price\nprice(...)\nother.call(a, ...)")
                       + block("markdown", "[no](nope.md)") + "\n[g](docs/guide.md)\n", code=0)
        self.clean(d)

    def test_readers_own_project(self):
        d = self.check(block("json", '{"scripts": {"dev": "shopkit"}}') + block("bash", "npm run dev\nnpx create-thing my-app\ncd my-app\nnpm run start:prod\nmake deploy-it") + "[g](docs/guide.md)\n", code=0)
        self.clean(d)

    def test_text_about_old_versions(self):
        d = self.check("# X\n\n[g](docs/guide.md)\n\n## Migrating from v1\n\n" + block("python", "from shopkit import checkout"), code=0)
        self.assertEqual(d["wrong"], [])

    def test_unknown_environment_variable_is_only_a_question(self):
        d = self.check("## Environment\n\nSet `SHOPKIT_COLOR`.\n", code=0)
        self.assertEqual(self.lines(d["check"]), [3])

    def test_dynamic_python_is_left_alone(self):
        self.write("src/shopkit/__init__.py", "def __getattr__(name):\n    return 1\n")
        self.clean(self.check(block("python", "import shopkit\nshopkit.anything(1)\nfrom shopkit import more"), code=0))

    def test_environment_variable_named_in_a_sentence(self):
        d = self.check("Set `SHOPKIT_SEP` to change it, for example `export SHOPKIT_SEP=_`.\n\nRun `export SHOPKIT_TAXX=1`.\n\nThe value `SHOPKIT_ODD` matters.\n", code=0)
        self.assertEqual(self.lines(d["check"]), [1, 3])
        self.assertIn("did you mean SHOPKIT_TAX?", d["check"][1]["message"])
        self.assertEqual(self.lines(d["skipped"]), [5])

    def test_missing_file_in_a_package_is_never_excused(self):
        d = self.check("The name rules are in `src/shopkit/rules.py`.\nCreate `shopkit/cores.py`.\nThe name list is in `docs/names.md`.\nSaved to `docs/out.md`.\n", code=0)
        self.assertEqual(self.lines(d["check"]), [1, 2, 3])
        self.assertIn("did you mean src/shopkit/core.py?", d["check"][1]["message"])
        self.assertEqual(self.lines(d["skipped"]), [4])

    def test_abbreviated_option(self):
        d = self.check("Use `--uni` too.\n" + block("bash", "shopkit 3 --uni 2"), code=0)
        self.assertEqual(self.lines(d["check"]), [1, 3])
        self.assertIn("only as an abbreviation of --unit", d["check"][0]["message"])

    def test_suggestions(self):
        d = self.check("[a](GUIDE.md) [b](docs/GIUDE.md)\n" + block("bash", "make deploy-all"), code=1)
        text = " ".join(x["message"] for x in d["wrong"])
        self.assertEqual(text.count("did you mean docs/guide.md?"), 2)
        self.assertIn("existing make targets are build, test", text)

    def test_counts_by_kind(self):
        d = self.check("[g](docs/guide.md)\n" + block("bash", "make test"), code=0)
        self.assertEqual((d["checked_by_kind"]["links"], d["checked_by_kind"]["script names"], d["checked_by_kind"]["Python examples"]), (1, 1, 0))
        out = self.call().stdout
        self.assertIn("Checked: 1 links, 1 script names.", out)
        self.assertIn("Nothing to compare for: file paths", out)

    def options(self, code, given, name="src/server.ts"):
        self.write(name, code)
        d = self.check(block("sh", f"node {name} {given}") + "[g](docs/guide.md)\n")
        pick = lambda rows: sorted(x["message"].split("`")[1].split()[-1] for x in rows)
        return pick(d["wrong"]), pick(d["check"]), [x["message"] for x in d["skipped"]]

    def test_javascript_options_are_read(self):
        given = "--port 1 -p 1 --data-dir x --listen 4000 --data-folder x"
        bad = ["--data-folder", "--listen"]
        for code in (
            "import { parseArgs } from 'node:util'\nconst { values } = parseArgs({\n  // --listen is gone\n  options: { port: { type: 'string', short: 'p' }, 'data-dir': { type: 'string' } },\n})",
            "import { parseArgs } from 'util'\nconst options = { port: { type: 'string', short: 'p' }, 'data-dir': { type: 'string' } } as const\nparseArgs({ options })",
            "import { Command } from 'commander'\nnew Command().option('-p, --port <n>', 'x').requiredOption('--data-dir <d>').parse()",
            "import yargs from 'yargs'\nyargs(process.argv.slice(2)).option('port', { alias: 'p', type: 'number' }).options({ dataDir: { type: 'string' } }).parse()",
            "const argv = require('minimist')(process.argv.slice(2), { alias: { p: 'port' } })\nrun(argv.port, argv['data-dir'])",
            "import arg from 'arg'\nconst a = arg({ '--port': Number, '-p': '--port', '--data-dir': String })\ngo(a['--port'])",
            "const a = process.argv.slice(2)\nconst i = a.indexOf('--port')\nif (a.includes('-p')) x()\nfor (const y of a) if (y.startsWith('--data-dir=')) z()",
        ):
            with self.subTest(code=code[:40]):
                self.assertEqual(self.options(code, given), (bad, [], []))

    def test_javascript_options_in_an_imported_file(self):
        self.write("src/args.ts", "export const wants = process.argv.includes('--fast')\n")
        self.assertEqual(self.options("import { wants } from './args.js'\ngo(wants)", "--fast --slow"), (["--slow"], [], []))

    def test_javascript_options_that_cannot_be_read(self):
        wrong, check, skipped = self.options("import { run } from 'some-framework'\nrun({ listen: 1 })", "--listen 4000 --data-folder x")
        self.assertEqual((wrong, check), ([], ["--data-folder"]))
        self.assertIn("not checked: couldn't read which options src/server.ts takes (--listen)", skipped[0])
        self.assertEqual(self.options("import http from 'node:http'\nhttp.createServer().listen(1)", "--listen 4000")[0], ["--listen"])

    def test_package_command_written_in_shell(self):
        self.write("package.json", json.dumps({"name": "shopkit", "bin": {"shopsh": "bin/shop"}}))
        self.write("bin/shop", "#!/bin/sh\nexec something \"$@\"\n")
        d = self.check(block("sh", "shopsh --slow") + "[g](docs/guide.md)\n", code=0)
        self.assertEqual(self.lines(d["skipped"]), [2])

    def test_options_through_a_package_script(self):
        self.write("package.json", json.dumps({"name": "shopkit", "scripts": {"start": "node src/server.ts"}, "bin": {"shopjs": "dist/cli.js"}}))
        self.write("src/server.ts", "if (process.argv.includes('--port')) go()\n")
        self.write("src/cli.ts", "program.option('--fast')\n")
        d = self.check(block("sh", "npm start -- --port 1\nnpm start -- --prt 1\nshopjs --fast\nshopjs --slow") + "Use `--port`.\n", code=1)
        self.assertEqual(self.lines(d["wrong"]), [3, 5])
        self.assertIn("did you mean --port?", d["wrong"][0]["message"])

    def test_scripts_in_other_languages_are_listed(self):
        self.write("scripts/go.sh", "case $1 in --fast) ;; esac\n")
        self.write("scripts/go.py", "import sys\nprint(sys.argv)\nslow = 1\n")
        d = self.check(block("sh", "bash scripts/go.sh --fast\nbash scripts/go.sh --slow\npython scripts/go.py --slow"), code=0)
        self.assertEqual(self.lines(d["skipped"]), [3, 4])

    def test_javascript_exports_by_path(self):
        self.write("src/format.ts", "// export const excerpt = 1\nexport function shorten(x: string) { return x }\nexport const day = 1, week = 7\nexport { inner as outer }\nexport * from './more.js'\nexport type Row = {}\n")
        self.write("src/more.ts", "export async function extra() {}\n")
        self.write("src/open.ts", "export * from 'elsewhere'\n")
        self.write("lib/old.js", "module.exports = { one, two: 2 }\nmodule.exports.three = 3\n")
        d = self.check(block("js", 'import { excerpt, day } from "./src/format.ts";\nimport { shorten, week, outer, extra, type Row } from "./src/format";\nimport { inner } from "./src/format.js";\n'
                                   'import * as f from "./src/format.ts";\nf.day; f.month;\nimport { anything } from "./src/open.ts";\nimport def from "./src/format.ts";\n'
                                   'const { one, two, three, four } = require("./lib/old");\nimport App from "./App.jsx";\nimport { x } from "./src/formats.ts";'), code=1)
        self.assertEqual(self.lines(d["wrong"]), [2, 4, 5, 8, 9])
        self.assertEqual([(x["line"], "did you mean src/format.ts?" in x["message"]) for x in d["check"]], [(7, False), (11, True)])
        self.assertEqual(self.lines(d["skipped"]), [10])

    def test_variables_in_a_table(self):
        self.write("src/config.ts", "export const port = process.env.PORT, size = process.env.MAX_NOTE_LENGTH\n")
        d = self.check("| Setting | Default |\n|---|---|\n| `PORT` | 1 |\n| `MAX_NOTE_SIZE` | `SOME_THING` |\n| HOSTNAMES | x |\n\n| Code | Meaning |\n|---|---|\n| `BAD_THING` | y |\n\n| Name | Does |\n|---|---|\n| `NOTE_DIR` | y |\n| GET | y |\n", code=0)
        self.assertEqual(self.lines(d["check"]), [4, 5, 13])
        self.assertEqual(sorted(self.lines(d["skipped"])), [4, 9])

    # --run

    def test_run_skips_only_the_risky_line(self):
        d = self.check(block("bash", "shopkit 3 --unit 2\nshopkit 3 ~/Downloads\nshopkit three"), "--run", code=0)
        self.assertEqual(d["blocks_run"], 1)
        self.assertEqual([(x["line"], "outside the project" in x["message"]) for x in d["skipped"]], [(3, True)])
        self.assertEqual(len(d["check"]), 1)

    def test_run_skips_lines_that_need_a_skipped_one(self):
        self.write("keep.txt", "x")
        d = self.check(block("bash", "curl -o data.txt https://example.com\ncat data.txt\necho ok\ncd ~/x\necho no") + block("bash", "if true; then\n  rm keep.txt\nfi\necho ok"), "--run", code=0)
        self.assertEqual(self.lines(d["skipped"]), [2, 3, 5, 6, 9])
        self.assertEqual(d["blocks_run"], 1)

    def test_run_does_not_enter_a_folder_that_was_never_cloned(self):
        d = self.check(block("bash", "git clone https://example.com/shopkit\ncd shopkit\nshopkit 3") + block("bash", "echo ok"), "--run", code=0)
        self.clean(d)
        self.assertEqual(d["blocks_run"], 1)

    def test_run_names_the_placeholder(self):
        d = self.check(block("pycon", ">>> from shopkit import price\n>>> price(...)"), "--run", code=0)
        self.assertEqual(d["skipped"][0]["message"], "`price(...)` contains a placeholder")

    def test_run_finds_wrong_output(self):
        text = "\n" + block("pycon", ">>> from shopkit import price\n>>> price(2)\n11\n>>> price(2, unit=4)\n8\n>>> price(3)")
        d = self.check(text, code=0)
        self.assertIsNone(d["blocks_run"])
        d = self.check(text, "--run", code=1)
        self.assertEqual(self.lines(d["wrong"]), [4])
        self.assertEqual(d["blocks_run"], 1)

    def test_run_allows_output_that_varies(self):
        d = self.check(block("pycon", ">>> import time, os\n>>> from shopkit import price, Cart\n>>> time.time()\n123.4\n>>> os.urandom(2)\nb'ab'\n>>> Cart('a')\n<shopkit.core.Cart object at 0x7f1>\n"
                             ">>> {'b': 1, 'a': 2}\n{'a': 2, 'b': 1}\n>>> list(range(50))\n[0, 1, ..., 49]\n>>> price(None)\nTraceback (most recent call last):\n    ...\nTypeError: something"), "--run", code=0)
        self.assertEqual(d["wrong"], [])

    def test_run_skips_risky_blocks_and_leaves_project_alone(self):
        self.write("keep.txt", "x")
        risky = ["rm keep.txt", "pip install x", "sudo ls", "curl https://example.com", "npm publish", "echo x > /tmp/../etc/x", "touch ~/x", "unknowntool --go"]
        d = self.check("[g](docs/guide.md)\n" + "".join(block("bash", x) for x in risky) + block("python", "import shutil\nshutil.rmtree('src')")
                       + block("bash", "echo changed > keep.txt") + block("python", "open('made.txt', 'w').write('x')"), "--run", code=0)
        self.assertEqual(len(d["skipped"]), len(risky) + 1)
        self.assertEqual(d["blocks_run"], 2)
        self.assertEqual((self.root / "keep.txt").read_text(), "x")
        self.assertFalse((self.root / "made.txt").exists())

    def test_run_hides_credentials(self):
        d = self.check(block("pycon", ">>> import os\n>>> 'MY_API_TOKEN' in os.environ, 'PLAIN' in os.environ\n(False, True)"), "--run", code=0, env={"MY_API_TOKEN": "s", "PLAIN": "1"})
        self.assertEqual(d["blocks_run"], 1)

    def test_run_accepts_bytes_on_stdout(self):
        code = ">>> import sys\n>>> n = sys.stdout.buffer.write(b'raw\\n')\nraw\n>>> print('é')\né\n>>> print(sys.stdout.encoding)\nutf-8"
        d = self.check(block("pycon", code) + block("python", "import sys\nsys.stdout.write('x')\nsys.stdout.close()") + block("pycon", ">>> 1 + 1\n2"), "--run", code=0)
        self.assertEqual((d["blocks_run"], d["wrong"], d["check"]), (3, [], []), d)

    def test_run_times_out(self):
        d = self.check(block("python", "while True: pass") + block("pycon", ">>> 1 + 1\n2"), "--run", "--timeout", "1", code=0)
        self.assertIn("didn't finish", d["skipped"][0]["message"])
        self.assertEqual(d["blocks_run"], 1)

    def test_run_shell_uses_project_command(self):
        d = self.check(block("console", "$ shopkit 3 --unit 2\n6") + block("bash", "shopkit three"), "--run", code=0)
        self.assertEqual(d["blocks_run"], 2)
        self.assertEqual(self.lines(d["check"]), [6])

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_run_javascript(self):
        d = self.check(block("js", "const { total } = require('shopkit')\nconsole.log(total([1]))") + block("js", "const { sum } = require('shopkit')\nsum([1])"), "--run", code=1)
        self.assertEqual(self.lines(d["wrong"]), [6, 7])

    # notes and bad input

    def test_undocumented_is_a_note(self):
        d = self.check("[g](docs/guide.md) `price`\n", code=0)
        self.assertTrue(any("Cart" in x for x in d["undocumented"]))
        self.assertTrue(any("--unit" in x for x in d["undocumented"]))
        self.assertFalse(any("price" in x for x in d["undocumented"]))

    def test_cannot_check(self):
        self.write("README.md", "Just words.\n")
        self.assertEqual(self.call("README.md").returncode, 2)
        self.assertEqual(self.call("nope.md").returncode, 2)
        self.assertEqual(self.call("Makefile").returncode, 2)
        self.assertEqual(self.call("--python", "no-such-python").returncode, 2)
        self.assertEqual(self.call("--root", str(self.root / "nope")).returncode, 2)


class Safe(DocsCheck):
    """Only its own tests: the inherited ones are switched off below."""

    def test_pipe_outside_git_does_not_hang(self):
        os.mkfifo(self.root / "pipe")
        os.mkfifo(self.root / "docs" / "pipe.md")
        self.write("README.md", "[g](docs/guide.md)\n")
        r = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=20)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_run_never_touches_paths_outside_the_copy(self):
        far = self.root.parent / "far"
        far.mkdir()
        (far / "a").write_text("x")
        risky = [f'import shutil\nshutil.move("{far}/a", "{far}/b")', f'import os\nos.rename("{far}/a", "{far}/b")', f'open("{far}/c", "w").write("x")',
                 f'from pathlib import Path\nPath("{far}/a").replace("{far}/b")', 'open("../far/c", "w").write("x")', 'import os\nos.rename("index.js", "x.js")',
                 'open("/no-such-top-folder", "w").write("x")', 'from pathlib import Path\nPath("index.js").unlink()']
        fine = ['route = "/users/1"\nassert route.split("/")[1] == "users"', 'open("notes.txt", "w").write("x")', "print(1 / 2)"]
        d = self.check("[g](docs/guide.md)\n" + "".join(block("python", x) for x in risky + fine), "--run", code=0)
        self.assertEqual(sorted(p.name for p in far.iterdir()), ["a"])
        self.assertEqual((len(d["skipped"]), d["blocks_run"]), (len(risky), len(fine)), d["skipped"])
        self.write("tool.py", f'open("{far}/c", "w").write("x")\n')
        d = self.check("[g](docs/guide.md)\n" + block("bash", "python tool.py") + block("bash", "mv index.js x.js"), "--run", code=0)
        self.assertEqual((d["blocks_run"], [p.name for p in far.iterdir()]), (0, ["a"]))

    def test_run_copies_cannot_reach_out(self):
        far = self.root.parent / "far"
        far.mkdir()
        (self.root / "data").symlink_to(far)
        (self.root / "near").symlink_to(self.root / "docs")
        self.write(".env", "X=1")
        code = "import os\nfrom pathlib import Path\ntry: Path('data', 'hit').write_text('x')\nexcept OSError: pass\nPath('near', 'made').write_text('x')\n" \
               "assert not os.path.exists('.env')\nassert 'AA_URL' not in os.environ and os.environ['AA_SET_KEY'] == 'c'"
        d = self.check("[g](docs/guide.md)\n" + block("python", code), "--run", "--show-env", "--env", "AA_SET_KEY=c", code=0, env={"AA_URL": "postgres://u:hush@db/x"})
        self.assertEqual((d["blocks_run"], d["check"]), (1, []))
        self.assertEqual((list(far.iterdir()), [p.name for p in (self.root / "docs").iterdir()]), ([], ["guide.md"]))
        notes = self.said
        self.assertIn("Left out 1 link that points outside the project: data", notes)
        self.assertIn("Left out files that may hold secrets: .env", notes)
        self.assertIn("AA_URL", notes)
        self.assertNotIn("hush", notes)

    def test_example_that_needs_a_left_out_variable_is_not_called_wrong(self):
        code = block("python", "import os\nos.environ['AA_PAY_KEY']") + block("bash", "python pay.py")
        self.write("pay.py", "import os\nos.environ['AA_PAY_KEY']\n")
        d = self.check("[g](docs/guide.md)\n" + code, "--run", code=2, env={"AA_PAY_KEY": "hush"})
        self.assertEqual((d["wrong"], d["check"], d["left_out"]), ([], [], ["AA_PAY_KEY"]))
        self.assertIn("--env AA_PAY_KEY=test", d["skipped"][0]["message"])
        self.check("[g](docs/guide.md)\n" + code, "--run", "--env", "AA_PAY_KEY=test", code=0, env={"AA_PAY_KEY": "hush"})

    def test_too_big_to_copy_and_closed_output(self):
        self.write("README.md", "[g](docs/guide.md)\n")
        with open(self.root / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        r = self.call("--run")
        self.assertEqual(r.returncode, 2)
        self.assertRegex(r.stderr, r"GB.*huge\.bin.*--big")
        r = subprocess.Popen([sys.executable, str(SCRIPT), "--root", str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        r.stdout.close()
        self.assertEqual(r.wait(20), 2)


for _name in [n for n in dir(DocsCheck) if n.startswith("test_")]:
    setattr(Safe, _name, None)


if __name__ == "__main__":
    unittest.main()
