import base64
import contextlib
import gzip
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import quote

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"  # the scripts under test must leave nothing in the pack
sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PACK = HERE.parent / "skills" / "leak-check" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE.parent / "scripts") / "leak.py"
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("leak", SCRIPT)
leak = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leak)

# A sign-up service. BUG switches on planted mistakes, separated by commas.
APP = '''
import base64, gzip, hashlib, json, os, sqlite3, sys, tempfile, traceback, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
BUG = os.environ.get("BUG", "").split(",")

def note(msg):
    print(msg, file=sys.stderr)

def store(d):
    if os.environ.get("DB_DOWN"):
        raise sqlite3.OperationalError("cannot reach the database")
    con = sqlite3.connect("dev.db")
    con.execute("create table if not exists users(email, pw, note)")
    salt = os.urandom(8)
    pw = d["password"] if "plain" in BUG else hashlib.sha256(d["password"].encode()).hexdigest() if "sha" in BUG \\
        else (salt + hashlib.pbkdf2_hmac("sha256", d["password"].encode(), salt, 10)).hex()
    con.execute("insert into users values (?,?,?)", (d["email"], pw, d.get("note")))
    con.commit()

def mail(d):
    x = {"to": d["email"]}
    if "analytics" in BUG:
        x["props"] = base64.b64encode(json.dumps({"p": d["phone"]}).encode()).decode()
    r = urllib.request.Request(os.environ["MAIL_URL"] + "/send", gzip.compress(json.dumps(x).encode()), {"Content-Encoding": "gzip"})
    urllib.request.urlopen(r, timeout=1).read()

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def out(self, code, x):
        b = (x if isinstance(x, str) else json.dumps(x)).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self.out(200, {"up": True})
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        try:
            d = json.loads(raw)
        except ValueError:
            if "badbody" in BUG: note("could not parse body " + raw)
            return self.out(400, {"error": "not json"})
        note("signup started " + str(d.get("note")))
        try:
            store(d)
            if "last4" in BUG: note("card ending **** " + d["card"][-4:])
            if "mask" in BUG: note("charging " + d["card"][:6] + "****" + d["card"][-6:])
            if "temp" in BUG:
                with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f: f.write(d["address"])
            if "outside" in BUG:
                try: urllib.request.urlopen("https://metrics.invalid/x", timeout=1)
                except OSError: pass
            mail(d)
            self.out(201, {"ok": True})
        except Exception:
            if "crashlog" in BUG: note("signup failed " + json.dumps(d))
            self.out(500, traceback.format_exc() + repr(d) if "page" in BUG else {"error": "sorry"})
import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''

SCENARIO = '''
APP = {"start": %(start)r, "env": {"PORT": "{port}", "MAIL_URL": "{fake:mail}", "BUG": %(bug)r}, "wait": 15}
CONTROL_IN = %(control)r
ALLOW = [
    {"values": "email", "place": "db:users.email", "why": "account"},
    {"values": "email", "place": "outgoing:mail POST /send", "why": "welcome mail"},
]
def scenario(t):
    user = {"email": t.email, "password": t.password, "phone": t.phone, "address": t.address, "card": t.card, "note": t.control}
    with t.path("sign up"):
        t.request("POST", "/signup", json=user, expect=201)
    with t.path("broken json"):
        t.request("POST", "/signup", body='{"password": "' + t.token + '"', expect=400)
    with t.path("mail down"):
        t.fakes["mail"].drop()
        t.request("POST", "/signup", json=user, expect=500)
    with t.path("database down", env={"DB_DOWN": "1"}):
        t.request("POST", "/signup", json=user, expect="error")
'''


# Hands out sessions, logs every address, and jams for good once /jam is called.
SESSIONS = '''
import json, os, secrets, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        line = "request " + fmt % args
        print(line, file=sys.stderr)
        open("app.log", "a").write(line + "\\n")
    def out(self, code, x):
        b = json.dumps(x).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith("/jam"): open("jammed", "w").close()
        if self.path.startswith("/jam"): raise RuntimeError("the store is jammed")
        self.out(404, {})
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if os.path.exists("jammed"): return self.out(503, {})
        open("people.txt", "a").write(body)
        self.out(200, {"session": secrets.token_urlsafe(24), "code": "%06d" % (100000 + secrets.randbelow(899999))})
import socket; socket.getfqdn = lambda name="": name  # HTTPServer looks its name up, which can take half a minute on a Mac
HTTPServer(("127.0.0.1", int(os.environ["PORT"])), H).serve_forever()
'''


class Base(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name).resolve()

    def write(self, name, text):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))
        return p

    def leak(self, *args, env=None, apart=False):
        """In this process, to save start-up time. apart=True runs it as a user would."""
        args = [str(a) for a in args]
        if apart:
            r = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.dir, env={**os.environ, **(env or {})},
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
            return r.returncode, r.stdout + r.stderr
        out, back = io.StringIO(), os.getcwd()
        os.chdir(self.dir)
        try:
            with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = leak.main(args)
        finally:
            os.chdir(back)
        return code, out.getvalue()

    def app(self, bug="", control=("stderr:app", "db:users.note"), start=None, env=None, scenario=SCENARIO, apart=False):
        self.write("app.py", APP)
        self.write(".nobluff/leak.py", scenario % {"bug": bug, "control": list(control), "start": start or f"{sys.executable} app.py"})
        return self.leak("run", ".nobluff/leak.py", env=env, apart=apart)

    def cli(self, body, code="import sys; print(len(sys.stdin.read())); print('bad', file=sys.stderr); sys.exit(1)", head=""):
        self.write("tool.py", code)
        self.write("s.py", "import sys\nPY = sys.executable\nCONTROL_IN = 'stderr:tool'\n" + head + "\ndef scenario(t):\n" + textwrap.indent(textwrap.dedent(body), "    "))
        return self.leak("run", "s.py")


class Runs(Base):
    def test_clean_app_passes(self):
        # last4 is a fair mask, so it must not be reported
        code, out = self.app("last4", env={"HTTPS_PROXY": "http://127.0.0.1:9"}, apart=True)
        self.assertEqual(code, 0, out)
        self.assertIn("NOTHING FOUND", out)
        self.assertIn("4 paths, 0 gaps", out)
        self.assertFalse((self.dir / "dev.db").exists())

    def test_leaks_on_success_and_error_paths(self):
        code, out = self.app("plain,badbody,mask,temp,analytics,crashlog,page")
        self.assertEqual(code, 1, out)
        line = lambda text: 1 + next(i for i, x in enumerate(textwrap.dedent(APP).split("\n")) if text in x)
        for want in (r"db:users\.pw\n\s+password: readable \(dev\.db row 1\)\n\s+path: sign up\n\s+code: app\.py:%d " % line("insert into users"),
                     r"stderr:app\n\s+token: readable.*\n\s+path: broken json\n\s+code: app\.py:%d " % line("could not parse"),
                     r"card: masked, but shows 12 of 16",
                     r"temp:tmp\w+\.csv\n\s+address: readable",
                     r"outgoing:mail POST /send\n\s+phone: .*base64",
                     r"response:POST /signup 500\n(\s+.*\n)*?\s+path: mail down",
                     r"stderr:app\n(\s+.*\n)*?\s+.*password.*: readable.*\n\s+path: mail down\n\s+code: app\.py:%d " % line("signup failed")):
            self.assertRegex(out, want)

    def test_unsalted_hash_missing_control_and_unseen_call(self):
        code, out = self.app("sha,outside", control=["file:logs/app.log"])
        self.assertEqual(code, 1, out)
        self.assertIn("plain sha256, no salt", out)
        self.assertIn("never turned up in file:logs/app.log", out)
        self.assertIn("metrics.invalid", out)

    def test_app_that_does_not_start(self):
        self.write(".env", "API_KEY=do-not-open-me\n")
        code, out = self.app(start=f"{sys.executable} -c 'raise SystemExit(\"no settings\")'", env={"MY_SECRET_THING": "hush-hush-99"})
        self.assertEqual(code, 2, out)
        self.assertIn("no settings", out)
        self.assertIn(".env", out)
        self.assertIn("that may be logins", out)
        self.assertNotIn("do-not-open-me", out)
        self.assertNotIn("hush-hush", out)

    def test_command_line_tool(self):
        code, out = self.cli('with t.path("bad"):\n    t.run([PY, "tool.py"], input=t.password + t.control, expect="error", name="tool")',
                             "import sys; s = sys.stdin.read(); open('out.log', 'w').write(s); print(s[-24:], file=sys.stderr); sys.exit(3)")
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"file:out\.log\n\s+password: readable")

    def test_paths_that_prove_nothing(self):
        code, out = self.cli("pass")
        self.assertEqual(code, 2, out)
        self.assertIn("tried no paths", out)
        code, out = self.cli('with t.path("bad"):\n    t.run([PY, "tool.py"], input=t.email + t.control, expect="ok", name="tool")')
        self.assertEqual(code, 2, out)
        self.assertIn("expected ok", out)
        self.assertIn("never turned up", out)
        code, out = self.cli('with t.path("bad"):\n    t.run([PY, "tool.py"], input="hello", expect="error", name="tool")\n    nonsense')
        self.assertEqual(code, 2, out)
        self.assertIn("sent no fake values", out)
        self.assertIn("NameError", out)

    def test_real_secret_is_never_printed(self):
        key = "AKIA" + "Q7ZP4MWX2RT9KLBV"
        code, out = self.cli('with t.path("bad"):\n    t.run([PY, "tool.py"], input=t.email + t.control, expect="error", name="tool")',
                             f"import sys; s = sys.stdin.read(); print('AKIA' + 'Q7ZP4MWX2RT9KLBV', s[-23:], file=sys.stderr); sys.exit(1)")
        self.assertEqual(code, 1, out)
        self.assertIn("real-looking AWS access key", out)
        self.assertNotIn(key, out)

    def test_look_searches_rows(self):
        code, out = self.cli('with t.path("bad"):\n    t.run([PY, "tool.py"], input=t.email + t.control, expect="error", name="tool")\n'
                             '    t.look("db:people", [{"id": 1, "mail": t.email.upper()}])')
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"db:people\.mail\n\s+email: upper or lower case")

    def scene(self, code, text):
        self.write("app.py", code)
        self.write("s.py", f"APP = {{'start': {sys.executable + ' app.py'!r}, 'env': {{'PORT': '{{port}}'}}}}\n" + textwrap.dedent(text))
        return self.leak("run", "s.py")

    def test_tracked_secrets_claims_and_merging(self):
        code, out = self.scene(SESSIONS, """
            CONTROL_IN = "stderr:app"
            TRACK = ["session", "code"]
            ALLOW = [{"values": "session", "place": "response:POST /login 200", "why": "sign in"},
                     {"values": "email", "place": "file:people.txt", "why": "account data"}]
            CLAIMS = [{"claim": "Tokens stay out of logs", "values": "session", "never_in": ["stderr:*", "file:app.log"]},
                      {"claim": "Emails are never kept", "values": "email", "never_in": "file:*"},
                      {"claim": "Cards stay out of logs", "values": "card", "never_in": "stderr:*"},
                      {"claim": "Codes stay out of files", "values": "code", "never_in": "file:*"},
                      {"claim": "Deleted in 30 days", "ask": "needs the clean-up job"}]
            def scenario(t):
                with t.path("log in"):
                    r = t.request("POST", "/login?q=" + t.control, body=t.email, expect=200)
                    t.track("session", r.json()["session"])
                    t.track("code", r.json()["code"])
                    t.request("GET", "/me?token=" + r.json()["session"], expect=404)
                with t.path("me again"):
                    t.request("GET", "/me?token=" + r.json()["session"], expect=404)
            """)
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"LEAK  (stderr:app|file:app\.log)\n\s+session: readable.*\n\s+path: log in\n.*\n.*\n\s+same leak also in: ")
        self.assertIn("also on: me again", out)
        self.assertRegex(out, r"BROKEN\s+Tokens stay out")
        self.assertRegex(out, r"BROKEN\s+Emails are never kept")
        self.assertRegex(out, r"NOT CHECKED\s+Cards stay out.*\n\s+never sent card")
        self.assertRegex(out, r"NOT BROKEN\s+Codes stay out")
        self.assertRegex(out, r"ASK\s+Deleted")
        self.assertIn("PROBLEM: 1 leak,", out)

    def test_fresh_start_and_last_stderr_line(self):
        text = """
            CONTROL_IN = "stderr:app"
            def setup(t):
                t.request("GET", "/ready", expect=404)
            def scenario(t):
                with t.path("jam"):
                    t.request("GET", "/jam?q=" + t.token, expect="no answer")
                    t.request("GET", "/x?q=" + t.control, expect=404)
                with t.path("next"%s):
                    t.request("POST", "/login", body=t.name, expect=200)
            """
        code, out = self.scene(SESSIONS, text % "")
        self.assertRegex(out, r"GAP next")
        self.assertIn("no answer. Last on stderr: RuntimeError: the store is jammed", out)
        code, out = self.scene(SESSIONS, text % ", fresh=True")
        self.assertRegex(out, r"ok  next")
        self.assertIn(" 0 gaps", out)

    def test_control_line_for_a_log_without_values(self):
        text = """
            CONTROL_IN = [{"place": "stderr:tool", "path": "bad", "line": "%s"}]
            def scenario(t):
                with t.path("bad"):
                    t.run([sys.executable, "tool.py"], input=t.password, expect="error", name="tool")
            """
        code, out = self.cli("pass")
        self.write("tool.py", "import sys; sys.stdin.read(); print('payment refused, id 7', file=sys.stderr); sys.exit(1)")
        for line, want in (("payment refused", 0), ("order placed", 2)):
            self.write("s.py", "import sys\n" + textwrap.dedent(text % line))
            code, out = self.leak("run", "s.py")
            self.assertEqual(code, want, out)

    def test_bad_tracking(self):
        for track, call, say in (("[]", "t.track('s', 'abcdef123456')", "add 's' to TRACK"), ("['s']", "t.track('s', None)", "expected some text"),
                                 ("['s']", "t.track('s', '1234')", "too short"), ("['s']", "pass", "no path called t.track"), ("'s'", "pass", "TRACK is a list")):
            code, out = self.cli(f'with t.path("bad"):\n    t.run([PY, "tool.py"], input=t.email, expect="error", name="tool")\n    {call}', head=f"TRACK = {track}")
            self.assertEqual(code, 2, out)
            self.assertIn(say, out)

    def test_bad_scenarios(self):
        go = 'with t.path("x"):\n    t.request("GET", "/")'
        self.assertEqual(self.leak("run", "none.py")[0], 2)
        for head, say in (('ALLOW = [{"values": "email", "place": "*", "why": "x"}]', "too wide"),
                          ('ALLOW = [{"values": "email", "place": "db:users.*", "why": ""}]', "ALLOW entry needs"),
                          ('ALLOW = [{"values": "emial", "place": "db:users.*", "why": "x"}]', "unknown values"),
                          ('CONTROL_IN = "*"', "CONTROL_IN"), ('CONTROL_IN = []', "CONTROL_IN"),
                          ('VALUES = {"card": "4012888888881881"}', "somebody's card"),
                          ('VALUES = {"pet": "rex"}', "too short"), ('VALUES = {"env": "abcdefgh1234"}', "another name"),
                          ('APP = {"start": "x"}', "{port}"),
                          ('APP = {"start": "x {port}", "env": {"DATABASE_URL": "postgres://u:p@db.corp.example/x"}}', "not this machine"),
                          ("import nothing_like_this", "did not load"), ("", "no start command")):
            if say in ("not this machine", "no start command", "another name"):
                code, out = self.cli(go, head=head)
                self.assertEqual(code, 2, head + out)
                self.assertIn(say, out)
                continue
            p = self.write("s.py", "CONTROL_IN = 'stderr:tool'\n" + head + "\ndef scenario(t): pass\n")
            with self.assertRaises(leak.Stop, msg=head) as e:
                leak.load(p)
            self.assertIn(say, str(e.exception))


class Search(unittest.TestCase):
    def setUp(self):
        self.v = leak.make_values({})
        self.all = list(self.v.values())

    def names(self, text):
        return {h[1]: h[2] for h in leak.search(text, self.all)}

    def test_changed_forms(self):
        leak.self_test(self.v)
        t = {k: v.text for k, v in self.v.items()}
        card = " ".join(t["card"][i:i + 4] for i in range(0, 16, 4))
        phone = f"({t['phone'][2:5]}) {t['phone'][5:8]}-{t['phone'][8:]}"
        blob = base64.encodebytes(json.dumps({"pad": "x" * 70, "e": t["email"]}).encode()).decode()
        for name, text in (
                ("email", "q=" + quote(t["email"], safe="")), ("email", "q=" + quote(quote(t["email"], safe=""), safe="")),
                ("email", t["email"].upper()), ("email", t["email"].replace("@", "&#64;")), ("email", t["email"].split("@")[0]),
                ("email", blob), ("email", base64.b64encode(f"{t['email']}:x".encode()).decode()),
                ("email", "/img/" + base64.urlsafe_b64encode(b"a" + t["email"].encode()).decode()),
                ("password", json.dumps(json.dumps({"p": t["password"]}))), ("password", quote(t["password"])),
                ("password", t["password"].encode().hex()), ("password", t["password"][5:14] + "..."),
                ("card", card), ("card", card.replace(" ", "-")), ("phone", phone), ("phone", phone.replace(") ", ".")),
                ("id_number", t["id_number"].replace("-", "")), ("token", t["token"][:24] + "..."),
                ("name", t["name"].split()[1].lower()), ("address", t["address"].replace(" ", "+")),
                ("card", t["card"][:6] + "******" + t["card"][-5:]), ("phone", phone[:9] + " ****"),
                ("email", t["email"][:6] + "***@example.com"), ("id_number", t["id_number"][:3] + "-**-" + t["id_number"][-4:])):
            self.assertIn(name, self.names("first\nx=" + text + "\nlast"), (name, text))

    def test_fair_masks_and_ordinary_text_are_quiet(self):
        t = {k: v.text for k, v in self.v.items()}
        for text in (f"**** **** **** {t['card'][-4:]}", t["card"][:6] + "******" + t["card"][-4:], "********", t["email"][:2] + "***@example.com",
                     "nbfake_" + t["token"][7:11] + "..." + t["token"][-4:], "(***) ***-" + t["phone"][-4:], "***-**-" + t["id_number"][-4:],
                     "someone.else@example.com", "nbcontrol jobcontrols nbfake_ Row", "2026-01-02 03:04:05,123 INFO 555-0142 done in 12.5 ms", "... Row, Flat 9 ...",
                     base64.b64encode(os.urandom(3000)).decode(), os.urandom(3000).hex()):
            self.assertEqual(self.names(text), {}, text[:80])

    def test_weak_masks_fail_on_the_usual_fake_email(self):
        e = self.v["email"].text
        for rx in (r"[\w.]+@", r"\w+@", r"[\w.+]+@", r"(?<=\+)[^@]+"):
            self.assertIn("email", self.names("to " + re.sub(rx, "***@", e)), rx)
        self.assertEqual(self.names("to " + re.sub(r"[^@\s]+@", "***@", e)), {})

    def test_shared_pieces_point_at_nobody(self):
        v = leak.make_values({"work_email": "zqpetra.vandermeer@zqfigtree.example", "home_email": "zqhollis-brandt@zqfigtree.example",
                              "key_one": "zqshared-prefix-aaa111bbb222", "key_two": "zqshared-prefix-ccc333ddd444"})
        look = lambda text: sorted({h[1] for h in leak.search(text, list(v.values()))})
        self.assertEqual(look("mail to someone@zqfigtree.example from zqshared-prefix-"), [])
        self.assertEqual(look("ZQPETRA_VANDERMEER"), ["work_email"])
        self.assertEqual(look("key aaa111bbb222"), ["key_one"])

    def test_tracked_kinds(self):
        head = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
        jwt = leak.tracked_value("jwt", f"{head}.eyJzdWIiOiIxMjM0NTYifQ.q8Zr3vLx0Pd7TnKw5YbHs2")
        self.assertEqual(leak.search(f"{head}.eyJzdWIiOiI5OTkifQ.aaaaaaaaaaaaaaaaaaaaaa", [jwt]), [])
        self.assertTrue(leak.search("sig q8Zr3vLx0Pd7TnKw5YbHs2", [jwt]))
        link = leak.tracked_value("link", "http://127.0.0.1:8000/reset/kq8Zr3vLx0Pd7TnKw?next=home")
        self.assertEqual(link.text, "kq8Zr3vLx0Pd7TnKw")
        code = leak.tracked_value("code", "482913")
        self.assertTrue(leak.search("your code is 482913.", [code]))
        self.assertEqual(leak.search("took 14829135 ns, 48-29-13", [code]), [])

    def test_line_numbers(self):
        text = "\n".join(["ok"] * 900 + [self.v["email"].text] + ["ok"] * 900)
        self.assertEqual([h[0] for h in leak.search(text, self.all)], [901])

    def test_archives_and_utf16(self):
        e, notes = self.v["email"].text, []
        z = io.BytesIO()
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as f:
            f.writestr("xl/sheet1.xml", f"<c>{e}</c>")
        for b in (z.getvalue(), gzip.compress(e.encode()), e.encode("utf-16"), (e * 2).encode("utf-16-le")):
            self.assertIn("email", self.names("\n".join(x for _, x in leak.unpack("f", b, notes))))
        self.assertEqual(notes, [])
        leak.unpack("f", b"PK\x03\x04junk", notes)
        self.assertEqual(len(notes), 1)

    def test_values_belong_to_nobody(self):
        for _ in range(30):
            v = leak.make_values({})
            self.assertFalse(leak.luhn(v["card"].text))
            self.assertRegex(v["phone"].text, r"^\+1\d{3}55501\d\d$")
            self.assertRegex(v["id_number"].text, r"^9\d\d-00-\d{4}$")
            self.assertTrue(v["email"].text.endswith("@example.com"))


class Blame(Base):
    """The text a body-parser error leaves on stderr: the request body hangs off the error object."""
    DUMP = """request failed SyntaxError: Expected ',' or '}' in JSON
    at JSON.parse (<anonymous>)
    at parse (/x/node_modules/body-parser/lib/types/json.js:92:19)
    at next (/x/src/users.ts:3:9) {
  expose: true,
  body: '{"email":"a@b.example","password":"zq',
  type: 'entity.parse.failed'
}""".split("\n")
    USERS = """
        const r = Router();
        r.post('/users', (req, res) => {
          if (!req.body.password) return res.status(400).json({ error: 'password' });
        });
        """

    def blame(self, files, lines, at, **k):
        for name, text in files.items():
            self.write(name, text)
        return leak.Code(self.dir, None).by_dump(lines, at, Path("/x"), **k)

    def test_the_handler_is_named_not_the_route(self):
        app = "import x from 'y';\napp.use((err, req, res, next) => {\n  console.error('request failed', err);\n  res.status(500).end();\n});\n"
        for at in (0, 5):
            self.assertRegex(self.blame({"src/users.ts": self.USERS, "src/app.ts": app}, self.DUMP, at), r"^src/app\.ts:3, prints")

    def test_several_handlers_are_candidates(self):
        app = "app.use((err, req, res, next) => {\n  console.error(err);\n});\nprocess.on('x', (e) => {\n  log.error(e.stack);\n});\n"
        got = self.blame({"src/users.ts": self.USERS, "src/app.ts": app}, ["listening", *self.DUMP], 6)
        self.assertEqual(got, "one of src/app.ts:2, src/app.ts:5")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            leak.show(leak.merged([leak.Finding("leak", "password", "stderr:app", "line 6", "readable", "bad", got)]))
        self.assertIn("candidates: src/app.ts:2, src/app.ts:5.", out.getvalue())
        self.assertNotIn("likely", out.getvalue())

    def test_no_handler_and_no_dump(self):
        self.assertRegex(self.blame({"src/users.ts": self.USERS}, self.DUMP, 5), r"^no line found that prints errors.*users\.ts:3$")
        self.assertIsNone(self.blame({}, [*self.DUMP, "saved password zq"], 8))
        self.assertIsNone(leak.Code(self.dir, None).by_text('body {"password":"zq"}'))

    def test_python_traceback(self):
        lines = ["startup", "job failed", "Traceback (most recent call last):", '  File "/x/pay.py", line 1, in <module>', "    pay()", "ValueError: bad card 99"]
        code = "try:\n    pay()\nexcept Exception:\n    log.exception('job failed')\n"
        self.assertRegex(self.blame({"pay.py": "raise ValueError(f'bad card {c}')\n", "jobs.py": code}, lines, 5), r"^jobs\.py:4, prints")


class Static(Base):
    def test_finds_risky_lines_and_skips_fair_ones(self):
        self.write("web.py", """
            log.info("got %s", request.headers)
            data = request.get_json()
            logger.error("failed for %r", data)
            log.warning(f"login {user} {password}")
            raise ValueError(f"bad token {token}")
            app.run(debug=True)
            log.info("user %s logged in", user.id)
            log.info("password changed for %s", user_id)
            log.info("body %s", redact(request.json))
            log.info("used %d tokens", tokens)
            # log.info(request.body)
            """)
        self.write("api.js", """
            const axios = require('axios');
            console.log(`headers ${JSON.stringify(req.headers)}`);
            console.error('failed', err);
            res.status(500).send(err.stack);
            console.error('failed', err.message);
            console.log('no password given');
            """)
        self.write("tests/test_web.py", "print(request.headers)\n")
        code, out = self.leak("static")
        self.assertEqual(code, 1, out)
        got = sorted(re.findall(r"^check this  (\S+):(\d+):", out, re.M))
        self.assertEqual(got, [("api.js", "3"), ("api.js", "4"), ("api.js", "5"), ("web.py", "2"), ("web.py", "4"), ("web.py", "5"), ("web.py", "6"), ("web.py", "7")], out)

    def test_raw_bodies_request_lines_and_stored_forms(self):
        self.write("srv.py", """
            class H:
                def log_message(self, fmt, *args):
                    log.info("request " + fmt % args)

                def do_POST(self):
                    raw = self.rfile.read(9)
                    p = json.loads(raw)
                    log.warning("bad %s", raw.decode("utf-8", "replace"))
                    con.execute("INSERT INTO jobs VALUES(?)", (json.dumps({"job": "sms", "person": p}),))
                    blob = json.dumps(p)
                    con.execute("INSERT INTO jobs VALUES(?)", (blob,))
                    con.execute("INSERT INTO people VALUES(?)", (p["name"],))
                    con.execute("INSERT INTO prefs VALUES(?)", (json.dumps(p["theme"]),))
                    log.info("signed up %s", p["id"])
            """)
        self.write("quiet.py", """
            class H:
                def log_message(self, *args):
                    pass
            """)
        self.write("srv.js", """
            let body = '';
            req.on('data', c => { body += c; });
            const form = JSON.parse(body);
            log.warn('bad ' + body);
            console.log(req.method, req.url);
            app.use(morgan('combined'));
            db.query('INSERT INTO jobs VALUES($1)', [JSON.stringify(form)]);
            db.query('INSERT INTO people VALUES($1)', [form.name]);
            log.info('saved', form.id);
            """)
        code, out = self.leak("static")
        got = sorted((f, int(n)) for f, n in re.findall(r"^check this  (\S+):(\d+):", out, re.M))
        self.assertEqual(got, [("srv.js", 5), ("srv.js", 6), ("srv.js", 7), ("srv.js", 8), ("srv.py", 3), ("srv.py", 9), ("srv.py", 10), ("srv.py", 12)], out)

    def test_committed_files(self):
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        self.write("a.py", "x = 1\n")
        self.write(".env", "KEY=never-shown-value\n")
        self.write(".env.example", "KEY=\n")
        secret = "sk_live_" + "b7Qm2ZtR9xKp4LwV8nHs3Yd6"
        self.write("dist/app.js.map", json.dumps({"sourcesContent": [f"const k = '{secret}'"]}))
        subprocess.run([*git, "init", "-q", "."], cwd=self.dir, check=True)
        subprocess.run([*git, "add", "-A"], cwd=self.dir, check=True)
        code, out = self.leak("static")
        self.assertEqual(code, 1, out)
        self.assertIn("LEAK  .env: an .env file is committed", out)
        self.assertIn("LEAK  dist/app.js.map:1: real-looking Stripe live key", out)
        self.assertNotIn(".env.example", out)
        self.assertNotIn(secret, out)
        self.assertNotIn("never-shown", out)

    def test_clean_empty_and_missing(self):
        self.assertEqual(self.leak("static")[0], 2)
        self.assertEqual(self.leak("static", "nowhere")[0], 2)
        self.write("a.py", "print('hello')\n")
        code, out = self.leak("static")
        self.assertEqual(code, 0)
        self.assertIn("Zero proves nothing", out)


# Stands for an old app that is slow to die: it keeps the port, and hangs up on whoever calls.
LINGERS = """
import socket, threading, time
CONTROL_IN = "stderr:app"
def linger(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.settimeout(0.02)
    for _ in range(500):  # the first app may still hold the port
        try: s.bind(("127.0.0.1", port)); break
        except OSError: time.sleep(0.01)
    s.listen(5)
    def serve():
        end = time.time() + 0.6
        while time.time() < end:
            try: s.accept()[0].close()
            except OSError: pass
        s.close()
    threading.Thread(target=serve, daemon=True).start()
def scenario(t):
    with t.path("first"):
        t.request("POST", "/login", body=t.email, expect=200)
    t.stop()
    linger(t.port)
    with t.path("second"):
        t.request("POST", "/login", body=t.email, expect=200)
"""


class Safe(Base):
    def test_restart_waits_for_the_old_app_to_let_go_of_the_port(self):
        self.write("app.py", SESSIONS)
        self.write("s.py", f"APP = {{'start': {sys.executable + ' app.py'!r}, 'env': {{'PORT': '{{port}}'}}}}\n" + LINGERS)
        out = self.leak("run", "s.py")[1]
        self.assertNotIn("no answer", out)
        self.assertIn("ok  second: 1 step", out)

    def test_app_that_names_a_left_out_variable_is_a_gap(self):
        self.write("tool.py", "import os, sys\nprint(sys.stdin.read()[-24:], file=sys.stderr)\nos.environ['AA_PAY_KEY']\n")
        self.write("s.py", "import sys\nCONTROL_IN = 'stderr:tool'\ndef scenario(t):\n    with t.path('a'):\n"
                           "        t.run([sys.executable, 'tool.py'], input=t.email + t.control, expect='error', name='tool')\n")
        code, out = self.leak("run", "s.py", env={"AA_PAY_KEY": "hush"})
        self.assertEqual(code, 2, out)
        self.assertIn("--env AA_PAY_KEY=test", out)
        self.assertNotIn("NOTHING FOUND", out)

    def test_copies_cannot_reach_out(self):
        far = self.dir / "far"
        far.mkdir()
        proj = self.dir / "proj"
        self.write("proj/real/in.txt", "kept")
        (proj / "data").symlink_to(far)
        (proj / "near").symlink_to(proj / "real")
        self.write("proj/.env.local", "X=1")
        self.write("proj/tool.py", "import os, pathlib\ntry: pathlib.Path('data/hit').write_text('x')\nexcept OSError: pass\npathlib.Path('near/made').write_text('x')\n"
                                   "raise SystemExit(4 if 'AA_URL' in os.environ or os.path.exists('.env.local') else 0)\n")
        self.write("s.py", "import sys\nCONTROL_IN = 'stderr:tool'\ndef scenario(t):\n    with t.path('a'):\n        t.run([sys.executable, 'tool.py'], expect='ok', name='tool')\n")
        out = self.leak("run", "s.py", "--root", "proj", env={"AA_URL": "postgres://u:hush@db/x"})[1]
        self.assertIn("ok  a: 1 step", out)
        self.assertEqual((os.listdir(far), os.listdir(proj / "real")), ([], ["in.txt"]))
        self.assertIn("Left out 1 link that points outside the project: data", out)
        self.assertIn("Left out files that may hold secrets: .env.local", out)
        self.assertIn("AA_URL", out)
        self.assertNotIn("hush", out)
        with open(proj / "huge.bin", "wb") as f:
            f.truncate(3 * 10**9)  # takes no room on disk
        code, out = self.leak("run", "s.py", "--root", "proj")
        self.assertEqual(code, 2)
        self.assertRegex(out, r"GB.*huge\.bin.*--big")


if __name__ == "__main__":
    unittest.main()
