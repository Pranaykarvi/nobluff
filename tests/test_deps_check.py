import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import unquote

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent.parent
SCRIPTS = HERE / "skills" / "deps-check" / "scripts"
if not SCRIPTS.exists():
    SCRIPTS = HERE / "scripts"
SCRIPT = SCRIPTS / "deps.py"
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
import deps  # noqa: E402


def days_ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def pypi(days, count):
    return {"releases": {f"{i}.0": [{"upload_time_iso_8601": days_ago(days)}] for i in range(count)}}


def npm(days, count, latest="1.0.0"):
    return {"versions": {f"{i}.0.0": {} for i in range(count)}, "time": {"created": days_ago(days)}, "dist-tags": {"latest": latest}}


class FakeRegistry(BaseHTTPRequestHandler):
    pages = {
        "/pypi/requests/json": pypi(5000, 150), "/pypi/brand-new-thing/json": pypi(3, 1), "/pypi/reqests/json": pypi(400, 2),
        "/pypi/empty-name/json": {"releases": {}}, "/pypi/pyyaml/json": pypi(5000, 40), "/pypi/httpx/json": pypi(3000, 60), "/pypi/small-lib/json": pypi(900, 2),
        "/express": npm(5000, 200), "/preact": npm(4000, 200), "/crossenv": npm(3000, 2, "0.0.1-security"), "/@acme/ui": npm(900, 20),
    }

    def do_GET(self):
        path = unquote(self.path)
        body = self.pages.get(path)
        self.send_response(500 if "broken" in path else 200 if body is not None else 404)
        self.end_headers()
        self.wfile.write(json.dumps(body or {}).encode())

    def log_message(self, *a):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "project"
        self.venv = self.root.parent / "empty-venv"     # so results do not depend on this machine's packages
        self.root.mkdir()
        (self.venv / "lib" / "python3" / "site-packages").mkdir(parents=True)

    def write(self, files):
        for name, text in files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")

    def cli(self, *args):
        env = dict(os.environ, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1", PYTHONDONTWRITEBYTECODE="1", VIRTUAL_ENV=str(self.venv))
        return subprocess.run([sys.executable, str(SCRIPT), str(self.root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=env)

    def check(self, *args, code=None):
        r = self.cli("--json", *args)
        self.assertNotEqual(r.returncode, 2, r.stderr)
        d = json.loads(r.stdout)
        if code is not None:
            self.assertEqual(r.returncode, code, d["findings"])
        d["got"] = {(f["kind"], f["name"]): f for f in d["findings"]}
        return d

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def commit(self):
        if not (self.root / ".git").exists():
            self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "x")


class PythonTest(Base):
    def test_undeclared_import_is_a_problem(self):
        self.write({"pyproject.toml": '[project]\nname="app"\ndependencies=["requests>=2"]\n', "app.py": "import os\nimport requests\nimport fastjsonx\n"})
        d = self.check(code=1)
        self.assertEqual(list(d["got"]), [("missing", "fastjsonx")])
        self.assertEqual(d["findings"][0]["places"], ["app.py:3"])

    def test_clean_project_says_so(self):
        self.write({"requirements.txt": "requests==2.31\nPyYAML\nPillow\nopencv-python-headless\npython-dateutil\nscikit-learn\n",
                    "app/main.py": "import requests, yaml, cv2, sklearn.svm\nfrom PIL import Image\nfrom dateutil import parser\n"})
        r = self.cli()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("every import is declared", r.stdout)
        self.assertIn("yaml = PyYAML", r.stdout)

    def test_missing_names_the_real_package(self):
        self.write({"requirements.txt": "requests\n", "a.py": "import requests, yaml\n"})
        self.assertIn("package pyyaml", self.check(code=1)["got"][("missing", "yaml")]["message"])

    def test_import_name_declared_as_package(self):
        self.write({"requirements.txt": "bs5\ndotenv\n", "a.py": "import dotenv\nimport bs5\n"})
        self.assertIn("python-dotenv", self.check(code=0)["got"][("wrong-name", "dotenv")]["message"])

    def test_guarded_and_conditional_imports_are_not_missing(self):
        self.write({"requirements.txt": "requests\n", "a.py": """
import requests, sys, importlib.util
from contextlib import suppress
from typing import TYPE_CHECKING
try:
    import aaa_fast
except ImportError:
    import aaa_slow
with suppress(ImportError):
    import bbb
if sys.version_info < (3, 11):
    import tomli
if sys.platform == "win32":
    import winthing
if TYPE_CHECKING:
    from ccc import T
if importlib.util.find_spec("ddd"):
    import ddd
"""})
        d = self.check(code=0)
        self.assertEqual({k for k in d["got"]}, {("missing", "ccc")})
        self.assertIn("types only", d["findings"][0]["message"])
        self.assertIn("aaa_fast", d["guarded_undeclared"])

    def test_try_without_import_error_does_not_hide_it(self):
        self.write({"requirements.txt": "requests\n", "a.py": "import requests\ntry:\n    import nopkg\nexcept KeyError:\n    pass\n"})
        self.assertIn(("missing", "nopkg"), self.check(code=1)["got"])

    def test_local_relative_and_generated_modules(self):
        self.write({"pyproject.toml": '[project]\nname="my-app"\ndependencies=[]\n', "src/my_app/__init__.py": "", "src/my_app/a.py": "from . import b\nfrom my_app.b import x\nimport svc_pb2\n",
                    "src/my_app/b.py": "x=1", "tests/helpers.py": "", "tests/unit/test_a.py": "import helpers\nimport my_app\n", "tools/gen/thing.py": "", "run.py": "import sys\nsys.path.append('tools/gen')\nimport thing\n"})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_ignored_local_module_is_found_on_disk(self):
        self.write({"requirements.txt": "", ".gitignore": "generated.py\n", "generated.py": "", "a.py": "import generated\n"})
        self.git("init", "-q")
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_a_file_does_not_hide_the_package_it_is_named_after(self):
        self.write({"requirements.txt": "flask\n", "app/__init__.py": "", "app/redis.py": "import redis\n", "app/main.py": "import flask\n"})
        self.assertIn(("missing", "redis"), self.check(code=1)["got"])

    def test_dev_dependency_in_production_code(self):
        for text in ('[project]\nname="x"\ndependencies=[]\n[project.optional-dependencies]\ntests=["freezegun"]\n', '[project]\nname="x"\n[dependency-groups]\ndev=["freezegun",{include-group="z"}]\nz=[]\n',
                     '[tool.poetry]\nname="x"\n[tool.poetry.dependencies]\npython="^3.9"\n[tool.poetry.group.dev.dependencies]\nfreezegun="*"\n'):
            self.write({"pyproject.toml": text, "x/core.py": "import freezegun\n", "tests/test_x.py": "import freezegun\n"})
            d = self.check(code=1)
            self.assertEqual(d["got"][("dev-only", "freezegun")]["places"], ["x/core.py:1"])

    def test_dev_dependency_in_tests_is_fine(self):
        self.write({"requirements.txt": "", "requirements-dev.txt": "-r requirements.txt\npytest\nhypothesis\n", "tests/test_x.py": "import pytest, hypothesis\n", "conftest.py": "import pytest\n"})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_unused_leaves_out_tools_plugins_and_configured_packages(self):
        self.write({"requirements.txt": "leftover\nruff\npytest-cov\ntypes-requests\ngunicorn\nneatplugin\ncolorama; sys_platform=='win32'\n", "settings.py": "APPS = ['neatplugin.apps']\n"})
        self.assertEqual(list(self.check(code=0)["got"]), [("unused", "leftover")])

    def test_locked_requirements_are_not_called_unused(self):
        self.write({"requirements.txt": "certifi==1  # via requests\nrequests==2\n", "a.py": "import requests\n"})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_transitive_import_is_only_a_check(self):
        self.write({"requirements.txt": "fastapi\n", "a.py": "import fastapi\nfrom starlette.requests import Request\n"})
        self.assertIn("arrives with fastapi", self.check(code=0)["got"][("missing", "starlette")]["message"])

    def test_google_namespace(self):
        self.write({"requirements.txt": "google-cloud-storage\nprotobuf\n", "a.py": "from google.cloud import storage\nfrom google.protobuf import message\nfrom google.cloud import bigquery\n"})
        d = self.check()
        self.assertEqual([k for k in d["got"] if k[0] == "missing"], [("missing", "google")])
        self.assertIn("google-cloud-bigquery", d["findings"][0]["message"])

    def test_setup_py_literals_and_computed_lists(self):
        self.write({"setup.py": "from setuptools import setup\nREQ=['requests']\nsetup(name='x', install_requires=REQ + ['six'], extras_require={'dev':['mock']})\n", "x.py": "import requests, six\n"})
        self.assertEqual(self.check(code=0)["findings"], [])
        self.write({"setup.py": "from setuptools import setup\nsetup(name='x', install_requires=load())\n"})
        self.assertIn("computes", self.check(code=0)["got"][("missing", "requests")]["message"])

    def test_setup_cfg_and_script_header(self):
        self.write({"setup.cfg": "[metadata]\nname = x\n[options]\ninstall_requires =\n    requests>=2\n    six\n", "x.py": "import requests, six\n",
                    "scripts/one.py": "# /// script\n# dependencies = [\"rich\"]\n# ///\nimport rich\n"})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_python_2_module(self):
        self.write({"requirements.txt": "", "a.py": "import urllib2\n"})
        self.assertIn("Python 2", self.check(code=1)["findings"][0]["message"])

    def test_monorepo_neighbour_is_a_check(self):
        self.write({"a/requirements.txt": "requests\n", "b/requirements.txt": "flask\n", "a/m.py": "import requests\n", "b/n.py": "import flask, requests\n"})
        self.assertIn("declared only in a/requirements.txt", self.check(code=0)["got"][("missing", "requests")]["message"])


    def test_import_that_is_never_used(self):
        self.write({"requirements.txt": "", "a.py": '"""Uses ghost_a."""\nimport ghost_a\nimport ghost_b\nfrom ghost_c import T\nimport ghost_d  # noqa\ndef f(x: "T"): return ghost_b.y\n'})
        got = self.check(code=1)["got"]
        self.assertEqual([k[1] for k, f in got.items() if "never used" in f["message"]], ["ghost_a"])

    def test_typo_joins_two_findings(self):
        self.write({"requirements.txt": "httpxx\nrequests\n", "a.py": "import httpx, requests\nhttpx.get\n"})
        d = self.check(code=1)
        self.assertEqual(list(d["got"]), [("typo", "httpx")])
        self.assertIn("declares httpxx: typo?", d["findings"][0]["message"])

    def test_package_with_a_suffix_is_not_a_typo(self):
        self.write({"requirements.txt": "libarchive-c\nrequests\n", "a.py": "import libarchive, requests\nlibarchive, requests\n"})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_similar_name_that_is_used_is_not_a_typo(self):
        self.write({"requirements.txt": "httpx\n", "a.py": "import httpx, httpx2\nhttpx, httpx2\n"})
        self.assertEqual(list(self.check(code=1)["got"]), [("missing", "httpx2")])


class JsTest(Base):
    def test_import_that_is_never_used(self):
        self.write({"package.json": {"name": "x"}, "a.ts": "import {p as gone} from 'ghost-a';\nimport used from 'ghost-b';\nconst dead = require('ghost-c');\nimport 'ghost-d';\nimport {t} from 'ghost-e';\nf(`${t}`, used);\n"})
        got = self.check(code=1)["got"]
        self.assertEqual(sorted(k[1] for k, f in got.items() if "never used" in f["message"]), ["ghost-a", "ghost-c"])

    def test_missing_and_dev_only(self):
        self.write({"package.json": {"name": "x", "dependencies": {"express": "4"}, "devDependencies": {"lodash": "4", "jest": "29"}},
                    "src/a.ts": "import express from 'express';\nimport {\n  a,\n  b\n} from 'made-up-lib/sub';\nconst _ = require('lodash');\n", "src/a.test.ts": "import _ from 'lodash';\n"})
        d = self.check(code=1)
        self.assertEqual(set(d["got"]), {("missing", "made-up-lib"), ("dev-only", "lodash")})
        self.assertEqual(d["got"][("missing", "made-up-lib")]["places"], ["src/a.ts:5"])

    def test_builtins_aliases_workspaces_and_types_are_not_missing(self):
        self.write({"package.json": {"name": "root", "private": True, "workspaces": ["packages/*"], "devDependencies": {"@types/estree": "1", "typescript": "5"}},
                    "tsconfig.json": '{\n // comment\n "compilerOptions": {"baseUrl": "./src", "paths": {"@/*": ["*"], "@lib/*": ["lib/*",]}},\n}', "src/util/x.ts": "",
                    "packages/a/package.json": {"name": "@acme/a"}, "packages/a/i.ts": "import fs from 'fs'; import p from 'node:path'; import r from 'fs/promises'",
                    "vite.config.ts": "export default { resolve: { alias: { '~ui': './ui', '@parts': './parts' } } }",
                    "src/m.ts": "import a from '@/x'; import b from '@lib/y'; import c from '@acme/a/z'; import d from 'util/x'; import e from '@parts/q';\n"
                                "import type { Node } from 'estree'; import './s.css'; import v from 'virtual:pwa'; import h from 'https://x.dev/y.js'; import i from '#internal';\n"})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_text_that_looks_like_an_import(self):
        self.write({"package.json": {"name": "x", "dependencies": {"react": "18"}}, "a.jsx": r"""import React from 'react';
// import a from 'commented';
/* require('blocked') */
const code = `import b from "templated"; ${f(`nested ${1}`)} require('t2')`;
const s = "import c from 'quoted'";
const re = /require\('regexed'\)/;
export const V = () => <p>Don't import d from here / there</p>;
obj.require('method');
"""})
        self.assertEqual(self.check(code=0)["findings"], [])

    def test_guarded_requires_and_optional_dependencies(self):
        self.write({"package.json": {"name": "x", "dependencies": {}, "optionalDependencies": {"fsevents": "2"}, "peerDependencies": {"react": "*"}},
                    "a.js": "try { require('maybe-one') } catch (e) {}\nimport('maybe-two').catch(() => null)\nrequire('fsevents'); require('react');\nif (process.env.X) { require('maybe-three') }\n"})
        d = self.check(code=0)
        self.assertEqual(list(d["got"]), [("missing", "maybe-three")])
        self.assertEqual(d["guarded_undeclared"], ["maybe-one", "maybe-two"])

    def test_vue_script_and_bundled_dev_dependency(self):
        self.write({"package.json": {"name": "x", "private": True, "dependencies": {"vue": "3"}, "devDependencies": {"vite": "5", "axios": "1"}},
                    "src/A.vue": "<template><p>don't</p></template>\n<script setup>\nimport axios from 'axios'\nimport z from 'zzz-ghost'\n</script>\n"})
        d = self.check(code=1)
        self.assertTrue(d["got"][("missing", "zzz-ghost")]["fails"])
        self.assertFalse(d["got"][("dev-only", "axios")]["fails"])

    def test_unused(self):
        self.write({"package.json": {"name": "x", "scripts": {"go": "toolx run"}, "dependencies": {"left-over": "1", "toolx": "1", "eslint-plugin-q": "1"}}, "a.js": "1\n"})
        self.assertEqual(list(self.check(code=0)["got"]), [("unused", "left-over")])


class SinceTest(Base):
    def test_only_new_findings_and_packages(self):
        self.write({"requirements.txt": "requests\n", "a.py": "import requests, oldghost\n"})
        self.commit()
        d = self.check("--since", "HEAD", code=0)
        self.assertEqual((d["findings"], d["older_findings"]), ([], 1))
        self.write({"requirements.txt": "requests\nflask\n", "b.py": "import flask, newghost\n"})
        d = self.check("--since", "HEAD", code=1)
        self.assertEqual((list(d["got"]), d["added"]), ([("missing", "newghost")], ["flask"]))

    def test_removed_declaration_is_new_breakage(self):
        self.write({"requirements.txt": "requests\nsix\n", "a.py": "import requests, six\n"})
        self.commit()
        self.write({"requirements.txt": "requests\n"})
        self.assertIn(("missing", "six"), self.check("--since", "HEAD", code=1)["got"])


    def test_offline_run_says_what_was_not_looked_up(self):
        self.write({"requirements.txt": "requests\n", "a.py": "import requests, oldghost\n"})
        self.commit()
        self.write({"requirements.txt": "requests\nflask\nrich\n", "b.py": "import flask, rich\n"})
        out = self.cli("--since", "HEAD").stdout
        self.assertIn("NOT LOOKED UP: 2 packages added since HEAD (flask, rich)", out)
        self.assertIn("--online", out)
        self.assertIn("1 older finding hidden; run without --since to see it", out)


class CannotCheckTest(Base):
    def code2(self, *args, says=""):
        r = self.cli(*args)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(says, r.stderr)

    def test_bad_input(self):
        self.code2(says="no Python or JavaScript")
        self.write({"a.py": "import requests\n"})
        self.code2(says="no dependency file")
        self.write({"pyproject.toml": "[project\n"})
        self.code2(says="pyproject.toml")
        self.write({"pyproject.toml": '[project]\nname="x"\n'})
        self.code2("--since", "HEAD", says="git ref")
        self.code2("--vet", "requests", says="pypi:NAME")

    def test_unreadable_source_is_reported(self):
        self.write({"requirements.txt": "", "a.py": "print 'x'\n", "b.py": "import os\n"})
        self.assertEqual(self.check(code=0)["not_read"][0]["file"], "a.py")


class OnlineTest(Base):
    @classmethod
    def setUpClass(cls):
        with mock.patch("socket.getfqdn", lambda name="": name):  # can take half a minute on a Mac
            cls.server = HTTPServer(("127.0.0.1", 0), FakeRegistry)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.at = ["--pypi-url", url, "--npm-url", url]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_vet(self):
        d = self.check(*self.at, "--vet", "pypi:requests==2.0", "npm:express@4", "npm:preact", "npm:@acme/ui", code=0)
        self.assertEqual(len(d["registry"]), 4)
        d = self.check(*self.at, "--vet", "pypi:brand-new-thing", "pypi:reqests", "pypi:ghostpkg", "pypi:empty-name", "npm:crossenv", code=1)
        says = {k[1]: f["message"] for k, f in d["got"].items()}
        self.assertIn("3 days old", says["brand-new-thing"])
        self.assertIn("popular requests", says["reqests"])
        self.assertIn("no package called ghostpkg", says["ghostpkg"])
        self.assertIn("no releases", says["empty-name"])
        self.assertIn("security", says["crossenv"])

    def test_online_looks_up_declared_and_missing(self):
        self.write({"requirements.txt": "requests\nghostpkg\nmine @ git+https://example.com/mine\n", "a.py": "import requests, ghostpkg, mine, yaml\n"})
        d = self.check(*self.at, "--online", code=1)
        self.assertEqual({r["name"] for r in d["registry"]}, {"requests", "ghostpkg", "pyyaml"})
        self.assertEqual(set(d["got"]), {("registry", "ghostpkg"), ("missing", "yaml")})

    def test_private_index_404_does_not_fail(self):
        self.write({"requirements.txt": "--extra-index-url https://pypi.acme.example/simple\nrequests\nacme-core\n", "a.py": "import requests, acme_core\n"})
        self.assertIn("may be private", self.check(*self.at, "--online", code=0)["got"][("registry", "acme-core")]["message"])

    def test_failed_lookup_is_never_a_pass(self):
        r = self.cli(*self.at, "--vet", "pypi:requests", "pypi:broken-one")
        self.assertEqual(r.returncode, 2)
        self.assertIn("COULD NOT LOOK UP", r.stdout)
        r = self.cli("--pypi-url", "http://127.0.0.1:9", "--vet", "pypi:requests")
        self.assertEqual(r.returncode, 2)


    def test_declared_but_nonexistent_is_a_problem_and_comes_first(self):
        self.write({"requirements.txt": "requests\nghostpkg\n", "a.py": "import requests, aaa_undeclared\naaa_undeclared.x\n"})
        d = self.check(*self.at, "--online", code=1)
        self.assertEqual((d["findings"][0]["name"], d["findings"][0]["level"]), ("aaa_undeclared", "problem"))
        self.assertIn("another name", d["findings"][0]["message"])
        ghost = d["got"][("registry", "ghostpkg")]
        self.assertEqual(ghost["level"], "problem")
        self.assertIn("no import of it", ghost["message"])
        self.assertEqual(len(d["findings"]), 2)

    def test_absent_package_is_printed_before_other_problems(self):
        self.write({"requirements.txt": "ghostpkg\n", "requirements-dev.txt": "requests\n", "a.py": "import requests, ghostpkg\nrequests, ghostpkg\n"})
        out = [l for l in self.cli(*self.at, "--online").stdout.splitlines() if l.startswith("PROBLEM")]
        self.assertIn("ghostpkg", out[0])
        self.assertIn("requests", out[1])

    def test_host_module_404_stays_a_check(self):
        self.write({"requirements.txt": "requests\n", "a.py": "import requests, bpy\nbpy.x\n"})
        self.assertFalse(self.check(*self.at, "--online", code=0)["got"][("missing", "bpy")]["fails"])

    def test_typo_with_registry_facts_is_one_finding(self):
        self.write({"requirements.txt": "httpxx\n", "a.py": "import httpx\nhttpx.get\n"})
        d = self.check(*self.at, "--online", code=1)
        self.assertEqual(list(d["got"]), [("typo", "httpx")])
        self.assertIn("no package called httpxx", d["findings"][0]["message"])

    def test_every_added_package_is_described(self):
        self.write({"requirements.txt": "requests\n", "a.py": "import requests\n"})
        self.commit()
        self.write({"requirements.txt": "requests\npyyaml\nsmall-lib\n", "a.py": "import requests, yaml, small_lib\n"})
        r = self.cli(*self.at, "--since", "HEAD", "--online")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"pyyaml: first published \d{4}-\d\d-\d\d, 40 releases\n")
        self.assertRegex(r.stdout, r"small-lib: .*2 releases  \(few releases")
        self.assertNotIn("NOT LOOKED UP", r.stdout)


class DevelopmentFolders(Base):
    def test_build_and_measuring_scripts_are_not_production_code(self):
        self.write({"package.json": '{"name": "x", "devDependencies": {"esbuild": "1", "rolldown": "1"}}', "src/index.ts": "export const a = 1\n",
                    "build/types.ts": "import 'rolldown'\n", "perf-measures/size/check.ts": "import 'esbuild'\n",
                    "runtime-tests/deno-jsx/deno.precompile.json": '{"imports": {"@std/assert": "jsr:@std/assert@^1"}}',
                    "runtime-tests/deno-jsx/a.test.tsx": "import { assertEquals } from '@std/assert'\n"})
        out = self.check(code=0)
        for name in ("esbuild", "rolldown", "@std/assert is imported"):
            self.assertNotIn("PROBLEM     " + name, out)
        self.write({"src/index.ts": "import 'esbuild'\n"})
        self.check(code=1)


class PartsTest(unittest.TestCase):
    def test_toml_reader(self):
        text = 'a.b = "x#y" # c\n[p]\nd = [\n "q>=1", # w\n \'z\',\n]\nt = {v = "1", e = ["m"]}\nm = """\nhi\n"""\nn = -3\ny = true\n[[s]]\nu = 1\n[[s]]\n"k.l" = "\\u0041"\n[s.w]\nz=0\n'
        self.assertEqual(deps.Toml(text).parse(), {"a": {"b": "x#y"}, "p": {"d": ["q>=1", "z"], "t": {"v": "1", "e": ["m"]}, "m": "hi\n", "n": -3, "y": True},
                                                   "s": [{"u": 1}, {"k.l": "A", "w": {"z": 0}}]})
        for bad in ("a = ", "[x", 'a = "b', "a = 1 b"):
            with self.assertRaises(ValueError):
                deps.Toml(bad).parse()

    def test_lookalikes(self):
        self.assertEqual(deps.lookalike("reqeusts", "py"), "requests")
        self.assertEqual(deps.lookalike("expres", "js"), "express")
        for name in ("requests", "flask", "pyserial", "my-company-lib"):
            self.assertIsNone(deps.lookalike(name, "py"))


class Safe(Base):
    def test_pipes_do_not_hang_and_closed_output_is_not_a_finding(self):
        (self.root / "requirements.txt").write_text("requests\n")
        (self.root / "a.py").write_text("import requests\n")
        for n in ("b.py", "package.json", "requirements-dev.txt"):
            os.mkfifo(self.root / n)
        cmd = [sys.executable, str(SCRIPT), str(self.root)]
        self.assertEqual(subprocess.run(cmd, stdout=subprocess.DEVNULL, timeout=20).returncode, 0)
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.stdout.close()
        self.assertEqual(p.wait(20), 2)


if __name__ == "__main__":
    unittest.main()
