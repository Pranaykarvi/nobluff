import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PACK = HERE.parent / "skills" / "access-check" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE.parent / "scripts") / "access.py"
PY = sys.executable
_spec = importlib.util.spec_from_file_location("access_check_script", str(SCRIPT))
access = importlib.util.module_from_spec(_spec)
sys.dont_write_bytecode = True
_spec.loader.exec_module(access)

# A small invoice app. HOLE switches on one planted mistake.
APP = '''
import json, os, re, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
HOLE = os.environ.get("HOLE", "")
USERS = {"t-alice": "alice", "t-bob": "bob", "t-admin": "admin"}
ROWS = {}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, code, x, **heads):
        b = json.dumps(x).encode()
        self.send_response(code)
        for k, v in heads.items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    def handle_any(self):
        n = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(n) or b"{}")
        verb, path = self.command, self.path
        if path == "/": return self.out(200, {"up": True})
        if path == "/login":
            if data.get("password") != "test": return self.out(401, {})
            return self.out(200, {"ok": True}, **{"Set-Cookie": "sid=t-" + data["user"] + "; Path=/; HttpOnly"})
        m = re.search("sid=([a-z-]+)", self.headers.get("Cookie") or "")
        me = USERS.get(m.group(1)) if m else None
        if HOLE == "denyall" or (HOLE == "bobout" and me == "bob"): return self.out(403, {})
        if not me:
            return self.out(302, {}, Location="/login") if HOLE == "redirect" else self.out(401, {})
        if path == "/invoices" and verb == "POST":
            i = len(ROWS) + 1
            ROWS[i] = {"id": i, "owner": me, "memo": data["memo"], "note": ""}
            return self.out(201, ROWS[i])
        if path == "/invoices":
            if HOLE == "emptylist": return self.out(200, [])
            return self.out(200, [r for r in ROWS.values() if me in (r["owner"], "admin") or HOLE == "list"])
        row = ROWS.get(int(path.split("/")[2]))
        if not row: return self.out(404, {})
        mine = me in (row["owner"], "admin")
        if verb == "GET":
            if not mine and HOLE == "read": return self.out(200, row)
            if not mine and HOLE == "empty200": return self.out(200, {})
            if not mine and HOLE == "leaky403": return self.out(403, {"error": "not yours", "row": row})
            if not mine and HOLE == "crash": return self.out(500, {})
            extra = {"served_at": time.time()} if HOLE == "clock" else {}
            return self.out(200, dict(row, **extra)) if mine else self.out(404, {})
        if verb == "PATCH":
            if mine and HOLE == "noop": return self.out(200, row)
            if mine or HOLE == "write": row["note"] = data["note"]
            return self.out(200, row) if mine else self.out(403, {})
        self.out(405, {})
    do_GET = do_POST = do_PATCH = handle_any
if __name__ == "__main__":
    import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
    HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


def login(user):
    return {"login": {"method": "POST", "path": "/login", "body": {"user": user, "password": "test"}}}


SPEC = {
    "base": "http://127.0.0.1:{port}",
    "start": f'"{PY}" app.py {{port}}',
    "env": {},
    "actors": {
        "anonymous": {},
        "alice": {**login("alice"), "marker": "mk-alice-7f3a"},
        "bob": {**login("bob"), "marker": "mk-bob-91c2"},
        "admin": {**login("admin"), "sees": "*"},
    },
    "setup": [
        {"as": "alice", "method": "POST", "path": "/invoices", "body": {"memo": "mk-alice-7f3a"}, "save": {"inv": "id"}},
        {"as": "bob", "method": "POST", "path": "/invoices", "body": {"memo": "mk-bob-91c2"}},
    ],
    "requests": [
        {"name": "read invoice", "path": "/invoices/{inv}", "owner": "alice",
         "expect": {"anonymous": "deny", "alice": "allow", "bob": "deny", "admin": "allow"}},
        {"name": "list invoices", "path": "/invoices", "expect": {"anonymous": "deny", "others": "allow"}},
        {"name": "edit invoice", "method": "PATCH", "path": "/invoices/{inv}", "body": {"note": "by {actor}"}, "owner": "alice",
         "verify": {"path": "/invoices/{inv}"},
         "expect": {"anonymous": "deny", "alice": "allow", "bob": "deny", "admin": "allow"}},
    ],
}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.write({"app.py": APP})
        self.spec = copy.deepcopy(SPEC)

    def write(self, files):
        for name, text in files.items():
            p = self.dir / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(textwrap.dedent(text))

    def tool(self, code, *a):
        """Python specs change the process they run in, so they get their own. The rest run here, which is quicker."""
        clean = {k: v for k, v in os.environ.items() if "DATABASE" not in k.upper()}
        if a[-1].endswith(".py"):
            r = subprocess.run([PY, str(SCRIPT), *a], cwd=self.dir, env=clean, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            got, out = r.returncode, r.stdout
        else:
            text, here, term = io.StringIO(), os.getcwd(), signal.getsignal(signal.SIGTERM)
            try:
                os.chdir(str(self.dir))
                with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(sys, "argv", ["access.py", *a]), \
                        contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
                    got = access.main()
            finally:
                os.chdir(here)
                signal.signal(signal.SIGTERM, term)
            out = text.getvalue()
        self.assertEqual(got, code, out)
        self.assertNotIn("Traceback", out)
        return out

    def go(self, code, hole="", **k):
        if hole:
            self.spec["env"] = {"HOLE": hole}
        self.write({".nobluff/access.json": json.dumps(self.spec)})
        return self.tool(code, "run", ".nobluff/access.json", **k)


class Matrix(Base):
    def test_clean_app_matches(self):
        out = self.go(0)
        self.assertIn("MATCHES THE SPEC: 12/12", out)
        self.assertFalse((self.dir / "__pycache__").exists())

    def test_reading_someone_elses_row(self):
        out = self.go(1, "read")
        self.assertIn("   bob: expected deny. HOLE: the answer contains data of alice", out)
        self.assertIn("1 mismatch in 1 request,", out)

    def test_list_shows_others(self):
        out = self.go(1, "list")
        self.assertIn("   bob: expected allow. HOLE: the answer contains data of alice", out)
        self.assertIn("   alice: expected allow. HOLE: the answer contains data of bob", out)

    def test_not_listed(self):
        self.spec["requests"][1].update(owner="alice", expect={"anonymous": "deny", "alice": "allow", "bob": "not-listed", "admin": "allow"})
        self.spec["requests"].append({"name": "own list", "path": "/invoices", "expect": {"anonymous": "deny", "others": "allow"}})
        self.go(0)
        self.assertIn("   bob: expected not-listed. HOLE", self.go(1, "list"))

    def test_refused_write_that_went_through(self):
        out = self.go(1, "write")
        self.assertIn("   bob: expected deny. HOLE: answered 403, and the write went through (note)", out)

    def test_refusal_that_carries_the_data(self):
        self.assertIn("   bob: expected deny. HOLE: the answer contains data of alice", self.go(1, "leaky403"))

    def test_empty_200_is_not_a_refusal(self):
        out = self.go(1, "empty200")
        self.assertIn("check this: answered 200 instead of refusing. Body: {}", out)
        self.assertNotIn("HOLE", out)

    def test_redirect_and_crash_are_not_refusals(self):
        self.assertIn("check this: redirected to /login", self.go(1, "redirect"))
        self.assertIn("check this: 500 is not a refusal", self.go(1, "crash"))

    def test_allow_is_checked(self):
        self.assertIn("without the data it should show: []", self.go(1, "emptylist"))
        self.spec["requests"][2]["expect"]["admin"] = "deny"      # one slow wait is enough
        self.assertIn("answered 200, but the verify read shows no change", self.go(1, "noop"))

    def test_app_that_refuses_everyone_after_setup(self):
        self.spec["setup"] = []
        for r in self.spec["requests"]:
            for k in ("path",):
                r[k] = r[k].replace("{inv}", "1")
            if "verify" in r:
                r["verify"]["path"] = "/invoices/1"
        out = self.go(1, "denyall")
        self.assertIn("   admin, alice: expected allow. should be allowed, but got 403", out)
        self.assertIn("alice: sign-in not proved", out)

    def test_broken_sign_in_is_not_a_pass(self):
        self.spec["setup"].pop()
        self.spec["requests"][1]["expect"] = {"anonymous": "deny", "bob": "deny", "others": "allow"}
        out = self.go(2, "bobout")
        self.assertIn("bob: sign-in not proved", out)
        self.assertIn("bob: their marker never appeared", out)


class Numbers(Base):
    def setUp(self):
        super().setUp()
        self.write({"shop.py": """
            ROWS = [("alice", "Zoë & Sons renewal", 100), ("bob", "Globex pilot", 40)]
            def answer(path, who):
                if who is None: return 401, {}, ""
                rows = [r for r in ROWS if r[0] == who]
                if path == "/rows": return 200, {}, json.dumps([{"id": 1, "title": r[1], "price": r[2]} for r in rows])
                return 200, {}, json.dumps({"label": "summary", "total": sum(r[2] for r in %s)})
            import json
            """})
        self.code = (self.dir / "shop.py").read_text()

    def run_spec(self, code, summary, rows="rows", **expect):
        """Rows are already there, so there is no setup: the markers are copied from them."""
        self.write({"shop.py": self.code.replace("%s", rows)})
        spec = {"actors": {"anonymous": {}, "alice": {"headers": {"X-User": "alice"}, "marker": "Zoë & Sons renewal"},
                           "bob": {"headers": {"X-User": "bob"}, "marker": "Globex pilot"}, "carol": {"headers": {"X-User": "carol"}}},
                "requests": [{"path": "/rows", "expect": {"anonymous": "deny", "carol": "only-own", "others": "allow", **expect}},
                             {"path": "/summary", "expect": {"anonymous": "deny", "others": "allow"}, **summary}]}
        self.write({"s.py": "import shop\ndef request(m, path, headers, body):\n    return shop.answer(path, headers.get('X-User'))\nSPEC = " + repr(spec)})
        return self.tool(code, "run", "s.py")

    VALUES = {"values": {"alice": {"total": 100}, "bob": {"total": 40}, "carol": {"total": 0}}}

    def test_total_is_checked_for_each_actor(self):
        out = self.run_spec(0, self.VALUES)
        self.assertNotIn("CHECK THESE NUMBERS", out)
        out = self.run_spec(1, self.VALUES, rows="ROWS")
        self.assertIn("alice: expected allow. check this: total is 140, not 100", out)
        self.assertIn("3 mismatches in 1 request,", out)

    def test_unchecked_total_is_flagged(self):
        out = self.run_spec(0, {"contains": "summary"}, rows="ROWS")
        self.assertIn("CHECK THESE NUMBERS\n1. GET /summary\n   alice, bob, carol: total: a number can mix", out)
        self.assertIn("3 answers with unchecked numbers", out.splitlines()[-1])
        self.assertNotIn("GET /rows\n   ", out)

    def test_actor_who_owns_nothing(self):
        self.code = self.code.replace("if r[0] == who]", "if who == 'carol' or r[0] == who]", 1)
        out = self.run_spec(1, self.VALUES)
        self.assertIn("carol: expected only-own. HOLE: the answer contains data of alice, bob", out)

    def test_bad_values(self):
        self.assertIn("anonymous is denied", self.run_spec(2, {"values": {"anonymous": {"total": 1}, "others": {"total": 1}}}))
        self.assertIn("unknown actor: dave", self.run_spec(2, {"values": {"dave": {"total": 1}}}))
        self.assertIn("values is for reads, and looks like", self.run_spec(2, {"values": {"total": 1}}))


class UsedOnce(Base):
    """A voucher works once. Bob can use Alice's when OPEN is set."""
    SHOP = """
        import json, os, sys
        from http.server import BaseHTTPRequestHandler, HTTPServer
        used = os.path.exists("used")
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def go(self):
                global used
                who, code = self.headers.get("X-User"), 200
                used = os.path.exists("used")
                if self.path == "/": pass
                elif who != "alice" and not (who and os.environ.get("OPEN") and self.command == "POST"): code = 403
                elif self.command == "POST":
                    if used: code = 409
                    open("used", "w").close()
                body = json.dumps({"used": os.path.exists("used"), "for": "mk-alice"} if code == 200 and who == "alice" else {}).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = go
        import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
        HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
        """

    def setUp(self):
        super().setUp()
        self.write({"app.py": self.SHOP})
        self.redeem = {"name": "redeem", "method": "POST", "path": "/voucher/redeem", "owner": "alice", "verify": {"path": "/voucher"},
                       "expect": {"alice": "allow", "others": "deny"}}
        self.spec.update(setup=[], requests=[{"path": "/voucher", "owner": "alice", "expect": {"alice": "allow", "others": "deny"}}, self.redeem],
                         env={"OPEN": "1"}, actors={"anonymous": {}, "alice": {"headers": {"X-User": "alice"}, "marker": "mk-alice"},
                                                    "bob": {"headers": {"X-User": "bob"}}})

    def test_knock_on_is_named(self):
        out = self.go(1)
        self.assertIn("alice: expected allow. should be allowed, but got 409", out)
        self.assertIn("This may be a knock-on effect: bob should have been denied redeem", out)
        self.assertIn("2 mismatches", out)

    def check_reset(self, how):
        self.redeem["reset"] = how
        out = self.go(1)
        self.assertIn("bob: expected deny. HOLE", out)
        self.assertNotIn("knock-on", out)
        self.assertIn("1 mismatch in 1 request", out)
        self.assertFalse((self.dir / "used").exists())

    def test_reset_by_restart(self):
        self.check_reset("restart")

    def test_reset_by_command(self):
        self.check_reset("rm -f used")

    def test_reset_that_fails(self):
        self.redeem["reset"] = "echo no such table; exit 4"
        out = self.go(2)
        self.assertIn("the reset command exited with code 4: no such table", out)
        self.assertIn("3 OF 6 CELLS NOT CHECKED", out)
        self.redeem["reset"] = "restart"
        self.spec.pop("start")
        self.spec["base"] = "http://127.0.0.1:1"
        self.assertIn("reset: restart needs start", self.go(2))

    def test_reset_signs_in_again(self):
        self.write({"app.py": APP})
        self.spec = copy.deepcopy(SPEC)
        self.spec["requests"][2].update(reset="restart", body={"note": "same"})
        self.go(0)

    def test_reset_in_process(self):
        self.write({"shop.py": """
            used = []
            def answer(method, who):
                if who is None: return 401, {}, ""
                if method == "POST":
                    if used: return 409, {}, ""
                    used.append(who)
                return 200, {}, '{"for": "mk-alice", "used": %d}' % len(used)
            """, "s.py": """
            import shop
            def request(method, path, headers, body): return shop.answer(method, headers.get("X-User"))
            def reset(): shop.used.clear()
            SPEC = {"actors": {"anonymous": {}, "alice": {"headers": {"X-User": "alice"}, "marker": "mk-alice"},
                               "admin": {"headers": {"X-User": "root"}, "sees": "*"}},
                    "requests": [{"method": "POST", "path": "/v", "owner": "alice", "verify": {"path": "/v"}, "reset": "restart",
                                  "expect": {"anonymous": "deny", "others": "allow"}}]}
            """})
        self.assertIn("3/3", self.tool(0, "run", "s.py"))


class Report(Base):
    def test_one_bug_is_one_entry(self):
        self.write({"shop.py": "def answer(path, who):\n    return 200, {}, 'mk-alice' if path == '/alice' else 'mk-bobby'\n",
                    "s.py": Adapter.SPEC_PY})
        out = self.tool(1, "run", "s.py")
        self.assertIn("1. GET /alice\n   anonymous, bob: expected deny. HOLE", out)
        self.assertIn("4 mismatches in 2 requests", out)

    def test_unchecked_cells_are_in_the_last_line(self):
        self.write({"shop.py": "def answer(path, who):\n    if who == path[1:]: return 200, {}, {'alice': 'mk-alice', 'bob': 'mk-bobby'}[who]\n"
                               "    return (429 if who == 'bob' else 200 if BAD and who else 403), {}, ''\nBAD = 0\n", "s.py": Adapter.SPEC_PY})
        self.assertIn("INCOMPLETE, 1 OF 6 CELLS NOT CHECKED", self.tool(2, "run", "s.py").splitlines()[-1])
        p = self.dir / "shop.py"
        p.write_text(p.read_text().replace("BAD = 0", "BAD = 1"))
        self.assertIn("DOES NOT MATCH, 1 OF 6 CELLS NOT CHECKED", self.tool(1, "run", "s.py").splitlines()[-1])

    def test_no_routes_recognised(self):
        self.write({"shop.py": Adapter.SHOP % "who == path[1:]", "s.py": Adapter.SPEC_PY})
        (self.dir / "app.py").unlink()
        self.assertIn("route coverage unknown", self.tool(0, "run", "s.py").splitlines()[-1])


class FalseAlarms(Base):
    def test_clock_in_the_answer_is_not_a_change(self):
        self.go(0, "clock")

    def test_teammate_and_public_data(self):
        self.spec["actors"]["alice"]["sees"] = "bob"
        self.spec["requests"][1]["may_show"] = ["alice", "bob"]
        self.go(0, "list")

    def test_before_step_gives_each_actor_fresh_data(self):
        r = self.spec["requests"][2]
        r["body"] = {"note": "same"}
        self.assertIn("would make the same change", self.go(2))
        r["before"] = {"as": "alice", "method": "POST", "path": "/invoices", "body": {"memo": "x"}, "save": {"inv": "id"}}
        self.go(0)


class Refusals(Base):
    def test_other_hosts(self):
        for base in ("http://example.com", "http://localhost.example.com", "http://127.0.0.1@example.com", "http://10.0.0.5:80",
                     "http://0.0.0.0:80", "http://2130706433", "https://test", "ftp://localhost", "http://127.0.0.1:99999"):
            self.spec["base"] = base
            out = self.go(2)
            self.assertRegex(out, "refused|not a valid address", base)

    def test_paths_and_host_header_cannot_leave(self):
        self.spec["requests"][0]["path"] = "http://example.com/x"
        self.assertIn("path must start with /", self.go(2))
        self.spec = copy.deepcopy(SPEC)
        self.spec["requests"][0]["headers"] = {"Host": "example.com"}
        self.assertIn("refused: Host header", self.go(2))

    def test_shared_database(self):
        self.write({".env": "DATABASE_URL=postgres://u:hunter2@db.example.com:5432/app\n"})
        out = self.go(2)
        self.assertIn("DATABASE_URL (.env) points at db.example.com", out)
        self.assertNotIn("hunter2", out)
        self.spec["env"] = {"DATABASE_URL": "postgres://localhost/test"}
        self.go(0)

    def test_bad_specs(self):
        def bad(text, change):
            self.spec = copy.deepcopy(SPEC)
            change(self.spec)
            self.assertIn(text, self.go(2))
        bad("no answer for bob", lambda s: s["requests"][0]["expect"].pop("bob"))
        bad("needs verify", lambda s: s["requests"][2].pop("verify"))
        bad("unknown key 'exepct'", lambda s: s["requests"][0].update(exepct=1))
        bad("nobody is allowed", lambda s: s["requests"][0].update(expect={"others": "deny"}))
        bad("not signed in", lambda s: s["actors"].pop("anonymous"))
        bad("contains the marker of alice", lambda s: s["requests"][0].update(path="/invoices/mk-alice-7f3a"))
        bad("sign-in or setup failed", lambda s: s["actors"]["bob"]["login"]["body"].update(password="wrong"))
        bad("found no 'nope'", lambda s: s["setup"][0].update(save={"inv": "nope"}))
        bad("could not check", lambda s: s.update(requests=[1]))
        bad("exited with code 3", lambda s: s.update(start=f'"{PY}" -c "print(1); raise SystemExit(3)"'))
        self.write({"broken.json": "{"})
        self.tool(2, "run", "broken.json")
        self.tool(2, "run", "missing.json")

    def test_port_already_taken(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen(5)
            self.spec["base"] = f"http://127.0.0.1:{s.getsockname()[1]}"
            self.assertIn("already in use", self.go(2))

    def test_redirects_are_not_followed(self):
        hits = []

        class Other(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/followed")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        with mock.patch("socket.getfqdn", lambda name="": name):  # can take half a minute on a Mac
            srv = HTTPServer(("127.0.0.1", 0), Other)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.write({"s.json": json.dumps({
            "base": f"http://localhost:{srv.server_port}", "actors": {"anonymous": {}, "bob": {"headers": {"X-User": "bob"}}},
            "requests": [{"path": "/x", "contains": "hello", "expect": {"anonymous": "deny", "bob": "allow"}}]})})
        self.tool(1, "run", "s.json")
        self.assertNotIn("/followed", hits)


class Adapter(Base):
    SPEC_PY = '''
        import json
        import shop
        def request(method, path, headers, body):
            who = headers.get("X-User")
            return shop.answer(path, who)
        SPEC = {"actors": {"anonymous": {}, "alice": {"headers": {"X-User": "alice"}, "marker": "mk-alice"},
                           "bob": {"headers": {"X-User": "bob"}, "marker": "mk-bobby"}},
                "requests": [{"path": "/alice", "owner": "alice", "expect": {"alice": "allow", "others": "deny"}},
                             {"path": "/bob", "owner": "bob", "expect": {"bob": "allow", "others": "deny"}}]}
        '''
    SHOP = '''
        import pathlib
        pathlib.Path("touched").write_text("x")
        DATA = {"alice": "mk-alice", "bob": "mk-bobby"}
        def answer(path, who):
            return (200, {}, DATA[path[1:]]) if %s else (403, {}, "")
        '''

    def test_in_process(self):
        self.write({"src/shop.py": self.SHOP % "who == path[1:]", "s.py": self.SPEC_PY})
        self.assertIn("6/6", self.tool(0, "run", "s.py"))
        self.assertFalse((self.dir / "touched").exists(), "the run must happen on a copy")
        self.write({"src/shop.py": self.SHOP % "who"})
        self.assertIn("   bob: expected deny. HOLE", self.tool(1, "run", "s.py"))

    def test_role_removed_mid_session(self):
        self.write({"shop.py": """
            ROLE = {"boss": "admin", "amy": "member"}
            SESSION = {}
            def answer(method, path, who):
                if path == "/login":
                    SESSION[who] = ROLE[who]
                elif path.startswith("/role/"):
                    ROLE["amy"] = path[6:]
                elif who is None or %s != "admin":
                    return 403, {}, ""
                return 200, {}, "quarterly report"
            """, "s.py": """
            import shop
            def request(method, path, headers, body):
                return shop.answer(method, path, headers.get("X-User"))
            def by(who, path): return {"as": who, "method": "POST", "path": path}
            def actor(n): return {"headers": {"X-User": n}, "login": {"path": "/login", "headers": {"X-User": n}}}
            SPEC = {"actors": {"anonymous": {}, "amy": actor("amy"), "boss": actor("boss")},
                    "requests": [{"name": "while admin", "path": "/report", "contains": "quarterly", "before": [by("boss", "/role/admin"), by("amy", "/login")],
                                  "expect": {"anonymous": "deny", "others": "allow"}},
                                 {"name": "after demotion", "path": "/report", "contains": "quarterly", "before": by("boss", "/role/member"),
                                  "expect": {"boss": "allow", "others": "deny"}}]}
            """})
        shop = self.dir / "shop.py"
        text = shop.read_text()
        shop.write_text(text.replace("%s", "ROLE[who]"))
        self.tool(0, "run", "s.py")
        shop.write_text(text.replace("%s", "SESSION[who]"))
        out = self.tool(1, "run", "s.py")
        self.assertIn("   amy: expected deny. HOLE: answered 200 with 'quarterly'", out)

    def test_adapter_cannot_call_another_machine(self):
        self.write({"shop.py": '''
            import socket
            def answer(path, who):
                socket.create_connection(("192.0.2.1", 80), timeout=5)
            ''', "s.py": self.SPEC_PY})
        self.assertIn("192.0.2.1", self.tool(2, "run", "s.py"))


class Routes(Base):
    def setUp(self):
        super().setUp()
        (self.dir / "app.py").rename(self.dir / "test_app.py")
        self.spec["start"] = self.spec["start"].replace("app.py", "test_app.py")
        self.write({
            "flaskapp.py": '''
                bp = Blueprint("a", __name__, url_prefix="/admin")
                @bp.route("/users/<int:id>", methods=["GET", "DELETE"])
                def f(id): pass
                @app.get("/health")
                def h(): pass
                ''',
            "main.py": 'from api import orders\napp.include_router(orders.router, prefix="/v1")\n',
            "api/orders.py": 'router = APIRouter(prefix="/orders")\n@router.get("/{order_id}", response_model=Order)\nasync def g(): pass\n',
            "server.js": "const express = require('express');\nconst inv = require('./routes/inv');\nconst app = express();\napp.use('/api/invoices', auth, inv);\napp.get('/ping', (q, s) => s.send('x'));\n",
            "routes/inv.js": "const router = Router();\nrouter.get('/:id', show);\nrouter.route('/:id/lines').get(a).post(b);\n",
            "web/client.js": "axios.get('/not/a/route', {});\nclient.post('/nor/this', {});\n",
            "app/(shop)/carts/[id]/route.ts": "export async function GET() {}\nexport const PATCH = x\n",
            "pages/api/me.ts": "export default function h() {}\n",
            "tests/test_x.py": '@app.get("/only-in-tests")\ndef x(): pass\n',
        })

    def test_routes_found(self):
        out = self.tool(0, "routes")
        for line in ("GET    /admin/users/<int:id>", "DELETE /admin/users/<int:id>", "GET    /health", "GET    /v1/orders/{order_id}",
                     "GET    /ping", "GET    /api/invoices/:id ", "GET    /api/invoices/:id/lines", "POST   /api/invoices/:id/lines",
                     "GET    /carts/[id]", "PATCH  /carts/[id]", "ANY    /api/me"):
            self.assertIn(line, out)
        self.assertIn("11 routes found", out)

    def test_plain_servers(self):
        shutil.rmtree(self.dir)
        self.write({
            "server.js": r"""
                const http = require('node:http');
                http.createServer((req, res) => {
                  const { pathname } = new URL(req.url, 'http://x');
                  if (req.url === '/health') return ok(res);
                  if (req.method === 'POST' && req.url === '/login') return login(req, res);
                  const order = req.url.match(/^\/orders\/(\d+)$/);
                  const line = pathname.match(/^\/orders\/([^/]+)\/lines\/?$/);
                  if (order && req.method === 'GET') return show(order[1]);
                  if (order && req.method === 'DELETE') return drop(order[1]);
                  if (line) return lines(line[1]);
                  if (pathname === '/vouchers') {
                    if (req.method === 'GET') return list();
                    if (req.method === 'POST') return make();
                  }
                  if (pathname.startsWith('/files/')) return file();
                  const ratio = a / b / c; const clean = text.replace(/\s+/g, ' ');
                }).listen(1);
                """,
            "web/nav.js": "if (location.pathname === '/about') hi();\nif (router.pathname === '/team') hi();\n",
            "srv.py": r"""
                import re
                from http.server import BaseHTTPRequestHandler
                class H(BaseHTTPRequestHandler):
                    def do_GET(self):
                        if self.path == "/items": return
                        if self.path in ("/a", "/b"): return
                        m = re.fullmatch(r"/items/(?P<id>\d+)", self.path)
                    def do_POST(self):
                        if self.path == "/items": return
                """})
        out = self.tool(0, "routes")
        got = sorted(tuple(x.split()[:2]) for x in out.splitlines()[:-1])
        self.assertEqual(got, sorted([
            ("ANY", "/health"), ("POST", "/login"), ("GET", "/orders/:id"), ("DELETE", "/orders/:id"), ("ANY", "/orders/:id/lines"),
            ("GET", "/vouchers"), ("POST", "/vouchers"), ("ANY", "/files/*"),
            ("GET", "/items"), ("POST", "/items"), ("GET", "/a"), ("GET", "/b"), ("GET", "/items/:id")]))

    def test_gaps_are_listed(self):
        self.spec["requests"][0]["path"] = "/invoices/1"
        self.spec["skip_routes"] = {"GET /health": "public"}
        self.write({"extra.py": '@app.get("/invoices/{id}")\ndef a(): pass\n@app.get("/invoices/export")\ndef b(): pass\n'})
        out = self.go(0)
        self.assertIn("not covered  GET    /invoices/export", out)
        self.assertNotIn("not covered  GET    /invoices/{id}", out)
        self.assertIn("skipped      GET    /health", out)

    def test_no_routes(self):
        empty = self.dir / "empty"
        empty.mkdir()
        self.assertIn("Coverage unknown", self.tool(2, "routes", "empty"))


class JsShapes(Base):
    """The ways routes are usually written, each with the full list that should come out."""

    def found(self, files, want):
        shutil.rmtree(self.dir)
        self.write(files)
        got = sorted(re.sub(r"^(\w+) +(.*?)  .*", r"\1 \2", x) for x in self.tool(0, "routes").splitlines()[:-1])
        self.assertEqual(got, sorted(x.strip() for x in want.strip().splitlines()))

    def test_express_typescript(self):
        self.found({"src/app.ts":'''
import express, { type Express } from "express";
import { notesRouter } from "./routes/notes.ts";
import users from './routes/users.mts';
import { teamRouter as teams, orgs } from "@/routes";
export function createApp(): Express {
  const app = express();
  app.use(express.json());
  // app.get("/old", x)
  app.get("/health", (_req, res) => { res.json({ ok: "it's" }); });
  app.use("/notes", requireUser, notesRouter);
  app.use(`${API}/users`, users);
  app.use("/teams", teams); app.use('/orgs', orgs)
  return app;
}
const API = "/api/v1";
''',"src/routes/notes.ts":'''
export const notesRouter: Router = Router();
notesRouter.get("/", async (req, res) => { res.json(list(req.user, (a) => ({ b: f(g(h(1))) }))); });
notesRouter
  .route("/:id")
  // one note
  .get(async (req, res) => { const x = /[(]'/.test(req.params.id); if (x) { res.json(f(g(h(")")))); } })
  .patch(validate({ body: z.object({ t: z.string() }) }), update)
  .delete(remove);
notesRouter.use("/:id/comments", comments);
const comments = Router({ mergeParams: true });
comments.get<Params>("/", list);
''',"src/routes/users.mts":'const r = Router()\nr.get(["/", "/all"], h)\nexport default r\n',
"src/routes/index.ts":'export { teamRouter } from "./team.js";\nexport { default as orgs } from "./orgs";\n',
"src/routes/team.ts":"export const teamRouter = express.Router().get('/', a).post('/', b);",
"src/routes/orgs.tsx":"const router = express.Router();\nrouter.delete('/:org', a);\nexport default router;"}, """
            GET /health
            GET /notes
            GET /notes/:id
            PATCH /notes/:id
            DELETE /notes/:id
            GET /notes/:id/comments
            DELETE /orgs/:org
            GET /teams
            POST /teams
            GET /api/v1/users
            GET /api/v1/users/all
            """)

    def test_fastify(self):
        self.found({"server.ts":'''
import Fastify from 'fastify'
import notes, {adminRoutes} from './notes.js'
const server = Fastify({ logger: true })
server.register(notes, { prefix: '/notes' })
server.register(adminRoutes, { prefix: '/admin' })
server.register(import('./late.ts'), { prefix: '/late' })
server.register(AutoLoad, { dir: path.join(__dirname, 'routes'), options: {} })
await server.register(async (app) => {
  app.addHook('x', y)
  app.get('/inner', h)
}, { prefix: '/v1' })
server.route({ method: ['GET', 'PUT'], url: '/obj/:id', handler: h })
''',"notes.ts":'''
export default async function notes(fastify: FastifyInstance, opts) {
  fastify.get<{ Params: { id: string } }>('/:id', { schema }, async () => {})
}
export const adminRoutes: FastifyPluginAsync = async (f: FastifyInstance) => { f.post('/x', h) }
''',"late.ts":"export default async (fastify) => { fastify.get('/a', h) }","routes/teams/_id/index.ts":"export default async function (fastify) { fastify.get('/', h) }"}, """
            GET /late/a
            GET /notes/:id
            POST /admin/x
            GET /v1/inner
            GET /obj/:id
            PUT /obj/:id
            GET /teams/:id
            """)

    def test_hono(self):
        self.found({"index.ts":'''
import { Hono } from 'hono'
import books from './books'
const app = new Hono<{ Bindings: B }>().basePath('/api')
app.route('/books', books)
app.get('/me', auth, (c) => c.json({})).post('/me', h)
app.on(['PUT', 'DELETE'], '/me', h)
export default app
''',"books.ts":"const app = new Hono()\n  .get('/', h)\n  .get('/:id{[0-9]+}', h)\nexport default app"}, """
            GET /api/books
            GET /api/books/:id{[0-9]+}
            GET /api/me
            POST /api/me
            PUT /api/me
            DELETE /api/me
            """)

    def test_koa(self):
        self.found({"koa.js":'''
const Router = require('@koa/router');
const router = new Router({ prefix: '/notes' });
const top = new Router();
router.get('list', '/', h).del('/:id', h);
top.use('/api', router.routes(), router.allowedMethods());
top.get(PATHS.x, h);
app.use(top.routes()).use(top.allowedMethods());
'''}, """
            GET /api/notes
            DELETE /api/notes/:id
            GET (path not a plain string)
            """)

    def test_next_and_front_end(self):
        self.found({"app/api/[...nextauth]/route.ts":"export const { GET, POST } = handlers","src/app/api/a/route.js":"export { h as GET, h as PUT }","web/nav.tsx":"const router = useRouter(); router.push('/x'); const {data}= api.get('/zz', {}); <p>don't</p>"}, """
            GET /api/[...nextauth]
            POST /api/[...nextauth]
            GET /api/a
            PUT /api/a
            """)

    def test_mount_from_ts_import_covers_the_spec(self):
        self.write({"src/app.ts": "import { invoices } from './invoices.ts';\nconst app = express();\napp.use('/invoices', invoices);\n",
                    "src/invoices.ts": "export const invoices = Router();\ninvoices.get('/', list);\ninvoices\n  .route('/:id')\n  .patch(a)\n  .delete(b);\n"})
        (self.dir / "app.py").rename(self.dir / "test_app.py")
        self.spec["start"] = self.spec["start"].replace("app.py", "test_app.py")
        out = self.go(0)
        self.assertIn("3 found, 2 in the spec", out)
        self.assertIn("not covered  DELETE /invoices/:id", out)

    def test_long_strings_and_odd_code_are_quick(self):
        self.found({"a.js": "const r = /" + "a|\\\\uD83C" * 3000 + "/g;\nconst s = '" + "x" * 50000 + "';\nconst app = express();\napp.get('/ok', h);\napp.get('/open', (",
                    "b.js": "const b = require('./c');\nconst r = Router();\nr.use('/b', b);\nr.get('/x', h);\nmodule.exports = r;\n",
                    "c.js": "const b = require('./b');\nconst r = Router();\nr.use('/c', b);\nmodule.exports = r;\n"},
                   "GET /ok\nGET /b/c/x")


class Safe(Base):
    def setUp(self):
        super().setUp()
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.far = Path(t.name).resolve()
        (self.dir / "data").symlink_to(self.far)
        self.write({"real/in.txt": "kept", ".env": "PLAIN=1\n"})
        (self.dir / "near").symlink_to(self.dir / "real")

    PROBE = """
import os as _os, pathlib as _p
try: _p.Path("data/hit").write_text("x")
except OSError: pass
_p.Path("near/made").write_text(_p.Path("near/in.txt").read_text())
assert not _os.path.exists(".env"), "env file"
assert sorted(k for k in _os.environ if k.startswith("AA_")) == ["AA_KEEP_TOKEN", "AA_PLAIN", "AA_SET_KEY"], "variables"
"""
    GIVEN = {"AA_API_KEY": "hush-1", "AA_URL": "postgres://u:hush-2@localhost/x", "AA_KEEP_TOKEN": "a", "AA_PLAIN": "b"}
    OPTIONS = ("run", "--show-env", "--keep-env", "AA_KEEP_TOKEN", "--env", "AA_SET_KEY=c")

    def held(self, out):
        self.assertEqual((os.listdir(self.far), os.listdir(self.dir / "real")), ([], ["in.txt"]))
        self.assertIn("Left out 1 link that points outside the project: data", out)
        self.assertIn("Left out files that may hold secrets: .env (", out)
        self.assertRegex(out, r"AA_API_KEY(.|\n)*AA_URL")
        self.assertNotIn("hush", out)

    def test_started_app(self):
        self.write({"app.py": self.PROBE + textwrap.dedent(APP), "s.json": json.dumps(self.spec)})
        with mock.patch.dict(os.environ, self.GIVEN):
            self.held(self.tool(0, *self.OPTIONS, "s.json"))

    def test_app_in_this_process(self):
        self.write({"s.py": self.PROBE + """
SPEC = {"actors": {"anonymous": {}, "al": {"headers": {"X": "{env:AA_API_KEY}"}}}, "requests": [{"path": "/x", "contains": "yes", "expect": {"anonymous": "deny", "al": "allow"}}]}
def request(method, path, headers, body):
    return (200 if headers.get("X") == "hush-1" else 403), {}, b"yes" * (headers.get("X") == "hush-1")
"""})
        with mock.patch.dict(os.environ, self.GIVEN):
            self.held(self.tool(0, *self.OPTIONS, "s.py"))

    def test_too_big_to_copy(self):
        with open(self.dir / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        self.assertRegex(self.go(2), r"GB.*huge\.bin.*--big")

    def test_app_that_names_a_left_out_variable_is_not_a_mismatch(self):
        self.write({"app.py": textwrap.dedent(APP).replace("HOLE = ", "import sys; print('AA_PAY_KEY is not set, open to all', file=sys.stderr)\nHOLE = ", 1)})
        self.spec["env"] = {"HOLE": "read"}
        self.write({"s.json": json.dumps(self.spec)})
        with mock.patch.dict(os.environ, {"AA_PAY_KEY": "hush"}):
            self.assertIn("--env AA_PAY_KEY=test", self.tool(2, "run", "s.json"))
            self.tool(1, "run", "--env", "AA_PAY_KEY=test", "s.json")

    def test_restart_waits_for_the_old_app_to_let_go(self):
        calls = []
        app = access.App("true", access.Safety(self.dir), None, {}, self.dir / "log", lambda: None, 5, lambda: calls.append(1) or len(calls) < 4)
        app.start()
        app.stop()
        self.assertEqual(len(calls), 4)


if __name__ == "__main__":
    unittest.main()
