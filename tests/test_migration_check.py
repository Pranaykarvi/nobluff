import atexit
import contextlib
import importlib.util
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
PACK = HERE.parent / "skills" / "migration-check" / "scripts"
SCRIPT = (PACK if PACK.exists() else HERE.parent / "scripts") / "migcheck.py"
PY = sys.executable
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("migcheck", SCRIPT)
migcheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migcheck)

INIT = """-- migrate:up
CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, name TEXT NOT NULL DEFAULT 'anon', phone TEXT, created_at TEXT);
CREATE INDEX users_name ON users(name);
CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, total NUMERIC(10,2));
CREATE TABLE log (id INTEGER PRIMARY KEY, user_id INTEGER, what TEXT);
CREATE TRIGGER users_ai AFTER INSERT ON users BEGIN INSERT INTO log(what) VALUES ('made; ok'); END;
-- migrate:down
DROP TABLE orders; DROP TABLE users; DROP TABLE log;
"""
KEEP = """CREATE TABLE users_new (id INTEGER PRIMARY KEY, email TEXT, name TEXT NOT NULL DEFAULT 'anon', phone TEXT, created_at TEXT{extra});
INSERT INTO users_new (id, email, name, phone, created_at) SELECT id, email, name, phone, created_at FROM users;
DROP TABLE users;
ALTER TABLE users_new RENAME TO users;
"""
OBJECTS = """CREATE INDEX users_name ON users(name);
CREATE TRIGGER users_ai AFTER INSERT ON users BEGIN INSERT INTO log(what) VALUES ('made; ok'); END;
"""


def section(out, title):
    if title == "PROBLEM":
        return section(out, "PROBLEM: DATA LOST OR WRONG") + section(out, "PROBLEM ONLY")
    title = title.replace(" ONLY", "")
    if f"\n{title}\n" not in out:
        return ""
    return out.split(f"\n{title}\n", 1)[1].split("\n\n")[0]


REAL = "RUN THESE ON THE REAL DATABASE (read-only, before the migration)"
VALUES = "CHECK THIS: CONVERTED VALUES"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, text):
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def git(self, *a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *a], cwd=self.dir, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def tool(self, *a, code=None, env=None):
        """Run main() in this process: starting Python each time would take most of the test's time."""
        out, here = io.StringIO(), os.getcwd()
        os.chdir(self.dir)
        try:
            with mock.patch.object(sys, "argv", ["migcheck.py", "--rows", "30", *a]), mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    got = migcheck.main()
                except SystemExit as e:
                    got = e.code
        finally:
            os.chdir(here)
        if code is not None:
            self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def lite(self, up, down=None, *a, code=None, init=INIT):
        self.write("m/001_init.sql", init)
        self.write("m/002_next.sql", "-- migrate:up\n" + up + (f"\n-- migrate:down\n{down}" if down else ""))
        return self.tool("--engine", "sqlite", "--migrations", "m", *a, code=code)


class Sqlite(Base):
    def test_safe_change_is_quiet(self):
        out = self.lite("ALTER TABLE users ADD COLUMN nick TEXT DEFAULT 'x';\nCREATE INDEX i ON users(nick);",
                        "DROP INDEX i;\nCREATE TABLE u2 (id INTEGER PRIMARY KEY, email TEXT, name TEXT NOT NULL DEFAULT 'anon', phone TEXT, created_at TEXT);\n"
                        "INSERT INTO u2 SELECT id, email, name, phone, created_at FROM users;\nDROP TABLE users;\nALTER TABLE u2 RENAME TO users;\n" + OBJECTS, code=0)
        self.assertIn("No problem found on this data.", out)
        self.assertNotIn("CHECK THIS", out)

    def test_careful_rebuild_is_no_problem(self):
        out = self.lite(KEEP.format(extra=", nick TEXT") + OBJECTS, code=0)
        self.assertEqual(section(out, "PROBLEM"), "")
        self.assertIn("deletes", section(out, "CHECK THIS"))  # cascade when foreign keys are on

    def test_cascade_is_a_problem_when_code_turns_foreign_keys_on(self):
        self.write("db.py", "conn.execute('PRAGMA foreign_keys = ON')\n")
        out = self.lite(KEEP.format(extra="") + OBJECTS, code=1)
        self.assertIn("orders: Your code turns foreign keys on (db.py:1)", section(out, "PROBLEM"))

    def test_rebuild_loses_objects(self):
        out = self.lite("CREATE TABLE users_new (id INTEGER PRIMARY KEY, email TEXT, name TEXT NOT NULL, phone TEXT, created_at TEXT);\n"
                        "INSERT INTO users_new SELECT * FROM users;\nDROP TABLE users;\nALTER TABLE users_new RENAME TO users;\n"
                        "CREATE TABLE o2 (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, total NUMERIC(10,2));\nINSERT INTO o2 SELECT * FROM orders;\n"
                        "DROP TABLE orders;\nALTER TABLE o2 RENAME TO orders;", code=1)
        bad = section(out, "PROBLEM")
        for x in ("Index on (name) is gone", "Trigger users_ai is gone", "Default 'anon' is gone", "Foreign key (user_id) to users is gone"):
            self.assertIn(x, bad)

    def test_rename_leaves_foreign_key_on_old_name(self):
        out = self.lite("ALTER TABLE users RENAME TO users_old;\nCREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, name TEXT NOT NULL DEFAULT 'anon', phone TEXT, created_at TEXT);\n"
                        "INSERT INTO users SELECT * FROM users_old;\nDROP TABLE users_old;\n" + OBJECTS, code=1)
        self.assertIn("now points at users_old", section(out, "PROBLEM"))

    def test_not_null_and_unique_depend_on_data(self):
        up = "CREATE TABLE users_new (id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT 'anon', phone TEXT, created_at TEXT);\n" \
             "INSERT INTO users_new SELECT * FROM users;\nDROP TABLE users;\nALTER TABLE users_new RENAME TO users;\n" + OBJECTS
        out = self.lite(up, code=1)
        data = section(out, REAL)
        self.assertIn("run query 1 below", section(out, "DEPENDS ON YOUR DATA"))
        self.assertIn("SELECT count(*) FROM users WHERE email IS NULL;", data)
        self.assertIn("HAVING count(*) > 1;", data)
        self.assertEqual(section(out, "PROBLEM"), "")
        self.tool("--engine", "sqlite", "--migrations", "m", "--assume", "users.email:notnull", "--assume", "users.email:unique", code=0)

    def test_backfill_before_not_null_passes(self):
        out = self.lite("UPDATE users SET phone = '' WHERE phone IS NULL;\n" + KEEP.format(extra="").replace("phone TEXT", "phone TEXT NOT NULL") + OBJECTS, code=0)
        self.assertIn("NULLs became ''", section(out, "NOTED"))

    def test_swapped_columns(self):
        out = self.lite(KEEP.format(extra="").replace("SELECT id, email, name, phone", "SELECT id, phone, name, email") + OBJECTS, code=1)
        self.assertIn("It now holds what was in phone", section(out, "PROBLEM"))

    def test_deliberate_update_is_not_a_problem_but_needs_a_yes(self):
        out = self.lite("UPDATE users SET email = lower(email);", code=1)
        self.assertIn("users.email", section(out, VALUES))
        self.assertEqual(section(out, "PROBLEM"), "")
        self.tool("--engine", "sqlite", "--migrations", "m", "--expect", "^users.email: The migration rewrites", code=0)

    def test_missing_rows(self):
        out = self.lite(KEEP.format(extra="").replace("FROM users;", "FROM users WHERE email <> '';") + OBJECTS, code=1)
        self.assertRegex(section(out, "PROBLEM"), r"users: \d+ of \d+ rows are gone")

    def test_drop_rename_and_old_code(self):
        self.write("app/user.py", "def call(user):\n    return user.phone\n")
        self.write("app/other.py", "phone = 'nothing to do with that table'\n")
        out = self.lite("ALTER TABLE users DROP COLUMN phone;\nALTER TABLE users RENAME COLUMN created_at TO made_at;", code=1)
        self.assertIn("users.phone: Column is gone", section(out, "PROBLEM"))
        self.assertIn("Column renamed to made_at. Its data was kept.", section(out, "CHECK THIS"))
        self.assertIn("app/user.py:2", out)
        self.assertNotIn("app/other.py", out)
        out = self.tool("--engine", "sqlite", "--migrations", "m", "--expect", r"^users\.phone: Column is gone", code=0)
        self.assertIn("ACCEPTED", out)

    def test_code_must_use_the_table(self):
        self.write("shop/pay.py", "def pay(order_id, amount):\n    # orders are paid here\n    charge(user, total=amount)\n    log('total', amount)\ndef add(total):\n    order_total = total\n    return total\n")
        drop = "ALTER TABLE orders DROP COLUMN total;"
        self.assertNotIn("use", section(self.lite(drop, code=1), "CHECK THIS"))
        for text, sure in (("db.execute('SELECT id, total FROM orders')", 1), ('q = """\nSELECT id,\n  total\nFROM orders o"""', 3), ("x = order.total", 0), ("class Order(Base):\n    total = Column()", 0),
                           ("knex('orders').select('total')", 0)):
            with self.subTest(text):
                self.write("a.py", text + "\ndef f(total): return total\n")
                check = section(self.lite(drop, code=1), "CHECK THIS")
                self.assertIn(f"still uses it: a.py:{sure}." if sure else "may still use it: a.py:", check)
                self.assertNotIn("pay.py", check)
        self.write("a.py", "orders = []\ndef f(orders): return orders\n")
        whole = "DROP TABLE orders;"
        self.assertNotIn("use it", self.lite(whole, code=1))
        self.write("a.py", "db.execute('DELETE FROM orders')\n")
        self.assertIn("still uses it: a.py:1.", self.lite(whole, code=1))

    def test_migration_that_does_nothing(self):
        for sql in "SELECT 1;", "UPDATE users SET name = 'x' WHERE 1 = 0;":
            self.assertIn("changed nothing", self.lite(sql, code=2))

    def test_moved_column_is_not_lost(self):
        out = self.lite("CREATE TABLE contact (user_id INTEGER, phone TEXT);\nINSERT INTO contact SELECT id, phone FROM users;\nALTER TABLE users DROP COLUMN phone;", code=0)
        self.assertIn("looks to be in contact.phone", out)

    def test_text_to_integer(self):
        out = self.lite("CREATE TABLE t2 (id INTEGER PRIMARY KEY, qty INTEGER);\nINSERT INTO t2 SELECT id, CAST(qty AS INTEGER) FROM t;\nDROP TABLE t;\nALTER TABLE t2 RENAME TO t;",
                        code=1, init="CREATE TABLE t (id INTEGER PRIMARY KEY, qty TEXT);")
        self.assertIn("'1,200' became 1.", section(out, "DEPENDS ON YOUR DATA"))
        self.tool("--engine", "sqlite", "--migrations", "m", "--assume", "t.qty:plain", code=0)

    def test_new_check_rule(self):
        up = "CREATE TABLE t2 (id INTEGER PRIMARY KEY, state TEXT CHECK (state IN ('on','off')));\nINSERT INTO t2 SELECT * FROM t;\nDROP TABLE t;\nALTER TABLE t2 RENAME TO t;"
        out = self.lite(up, code=1, init="CREATE TABLE t (id INTEGER PRIMARY KEY, state TEXT);")
        self.assertIn("SELECT count(*) FROM t WHERE NOT (state IN ('on','off'));", out)
        self.tool("--engine", "sqlite", "--migrations", "m", "--assume", "t:check:state IN ('on','off')", code=0)

    def test_down_steps(self):
        out = self.lite("CREATE TABLE extra (id INTEGER PRIMARY KEY);\nCREATE INDEX i ON users(email);", "DROP INDEX i;", code=1)
        self.assertIn("extra: After up then down: The down step leaves this table behind.", out)
        self.assertIn("fails when run again", out)
        out = self.lite("DROP INDEX users_name;", "SELECT 1;", code=1)
        self.assertIn("up again", out)
        out = self.lite("DROP INDEX users_name;", "DROP TABLE nope;", code=1)
        self.assertIn("down step: It fails at 002_next.sql:4", out)
        out = self.lite("DROP INDEX users_name;", "CREATE INDEX users_name ON users(name);", code=0)
        self.assertIn("dropped on purpose", section(out, "NOTED"))

    def test_seed_and_awkward_rows_both_run(self):
        seed = "INSERT INTO users (id, email, name) VALUES (1, 'a@x', 'A'), (2, 'b@x', 'B');\nDELETE FROM log;\n"
        self.write("seed.sql", seed)
        out = self.lite("CREATE UNIQUE INDEX u ON users(email);", None, "--seed", "seed.sql", code=1)
        self.assertRegex(out, r"Data: \d+ rows in 3 tables, 2 from the seed, \d+ made up\.")
        self.assertIn("users.email:unique", section(out, "DEPENDS ON YOUR DATA"))
        self.tool("--engine", "sqlite", "--migrations", "m", "--seed", "seed.sql", "--assume", "users.email:unique", code=0)
        self.write("seed.sql", seed + "INSERT INTO users (id, email, name) VALUES (3, 'a@x', 'C');\nDELETE FROM log;\n")
        out = self.lite("CREATE UNIQUE INDEX u ON users(email);", None, "--seed", "seed.sql", code=1)
        self.assertIn("on your seed data", section(out, "PROBLEM"))
        self.assertIn("3 rows in 1 table, all from the seed", out)

    def test_down_pairs_and_marker_styles(self):
        self.write("g/1_a.up.sql", "CREATE TABLE a (id INTEGER PRIMARY KEY, b TEXT);")
        self.write("g/1_a.down.sql", "DROP TABLE a;")
        self.write("g/10_c.up.sql", "ALTER TABLE a ADD COLUMN d TEXT;")
        self.write("g/10_c.down.sql", "ALTER TABLE a DROP COLUMN c;")
        self.write("g/2_b.up.sql", "ALTER TABLE a ADD COLUMN c TEXT;")
        out = self.tool("--engine", "sqlite", "--migrations", "g", code=1)
        self.assertIn("New: 10_c", out)
        self.assertIn("The down step leaves this column behind", out)
        self.write("h/1.sql", "-- +goose Up\n-- +goose StatementBegin\nCREATE TABLE a (id INTEGER PRIMARY KEY);\n-- +goose StatementEnd\n-- +goose Down\nDROP TABLE a;\n")
        self.assertIn("no earlier table", self.tool("--engine", "sqlite", "--migrations", "h", code=0))

    def test_base_ref_finds_new_edited_and_old_code(self):
        self.write("m/001_a.sql", "CREATE TABLE users (id INTEGER PRIMARY KEY, phone TEXT);")
        self.write("app.py", "user.phone\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a")
        self.write("m/001_a.sql", "CREATE TABLE users (id INTEGER PRIMARY KEY, phone TEXT, x TEXT);")
        self.write("m/002_b.sql", "ALTER TABLE users RENAME COLUMN phone TO tel;")
        self.write("app.py", "user.tel\n")
        out = self.tool("--engine", "sqlite", "--migrations", "m", "--base", "main", code=0)
        self.assertIn("001_a.sql: This migration was edited since main", out)
        self.assertIn("Code at main may still use it: app.py:1", out)
        self.assertNotIn("working folder", out)

    def test_bad_input(self):
        self.assertIn("no such migrations folder", self.tool("--migrations", "nope", code=2))
        self.write("m/001.sql", "CREATE TABLE a (id INTEGER PRIMARY KEY);")
        self.assertIn("pass --engine", self.tool("--migrations", "m", code=2))
        self.assertIn("could not check", self.tool("--engine", "sqlite", "--migrations", "m", "--new", "zzz", code=2))
        self.assertIn("earlier migrations fail", self.lite("SELECT 1;", code=2, init="CREATE TABEL x (id);"))
        self.assertIn("is not in a git repository", self.tool("--engine", "sqlite", "--migrations", "m", "--base", "main", code=2))
        self.git("init", "-q")
        self.assertIn("--base nope: no such git ref", self.tool("--engine", "sqlite", "--migrations", "m", "--base", "nope", code=2))
        real = self.dir / "real.db"
        out = self.lite(f"ATTACH DATABASE '{real}' AS r;\nCREATE TABLE r.x (id);", code=2)
        self.assertIn("refused", out)
        self.assertFalse(real.exists())
        self.assertIn("does not exist before", self.lite("SELECT 1;", None, "--assume", "users.nope:unique", code=2))


class Conversions(Base):
    INIT = "CREATE TABLE pay (id INTEGER PRIMARY KEY, amount {} NOT NULL, made_at TEXT);\nCREATE INDEX pay_made ON pay(made_at);"

    def go(self, up, *a, kind="TEXT", down=None, code=None):
        self.write("m/001.sql", self.INIT.format(kind))
        self.write("m/002.sql", "-- migrate:up\n" + up + (f"\n-- migrate:down\n{down}" if down else ""))
        return self.tool("--engine", "sqlite", "--migrations", "m", *a, code=code)

    PAISE = "ALTER TABLE pay ADD COLUMN paise INTEGER;\nUPDATE pay SET paise = CAST(amount AS INTEGER) * 100;"

    def test_text_money_cut_to_whole_numbers(self):
        out = self.go(self.PAISE, code=1)
        bad = section(out, "PROBLEM: DATA LOST OR WRONG")
        for x in ("'499.50' became 49900, not 49950", "'1,200'", "CAST(amount AS INTEGER) * 100", "old amount", "new paise"):
            self.assertIn(x, bad)
        self.assertRegex(bad, r"\n\s+'499\.50'\s+49900\n")
        self.assertNotIn("No problem found", out)

    def test_seed_rows_are_shown(self):
        self.write("seed.sql", "INSERT INTO pay (amount) VALUES ('499.50'), ('1,200'), ('10');")
        out = self.go(self.PAISE, "--seed", "seed.sql", code=1)
        self.assertIn("Your own seed rows show it too: 2 of 3 values.", section(out, "PROBLEM: DATA LOST OR WRONG"))

    def test_float_trap_and_the_right_way(self):
        out = self.go("ALTER TABLE pay ADD COLUMN paise INTEGER;\nUPDATE pay SET paise = CAST(amount * 100 AS INTEGER);", kind="NUMERIC(10,2)", code=1)
        self.assertRegex(out, r"0\.29\s+28\n")
        out = self.go("ALTER TABLE pay ADD COLUMN paise INTEGER;\nUPDATE pay SET paise = CAST(ROUND(amount * 100) AS INTEGER);", kind="NUMERIC(10,2)", code=0)
        self.assertIn("the new values look sound", section(out, "CHECK THIS"))

    def test_new_table_and_dates(self):
        out = self.go("CREATE TABLE ledger (pay_id INTEGER, paise INTEGER, day TEXT);\nINSERT INTO ledger SELECT id, CAST(amount AS INTEGER) * 100, substr(made_at, 1, 10) FROM pay;", code=1)
        self.assertIn("ledger.paise", section(out, "PROBLEM"))
        self.assertIn("ledger.day", section(out, VALUES))
        self.assertNotIn("ledger.pay_id", out)

    def test_kept_column_is_judged_on_how_the_output_looks(self):
        out = self.go("ALTER TABLE pay ADD COLUMN low TEXT;\nUPDATE pay SET low = lower(amount);", code=0)
        self.assertNotIn("worked back", out)
        self.assertIn("look sound", out)

    def test_copy_and_constant_are_quiet(self):
        out = self.go("ALTER TABLE pay ADD COLUMN amount2 TEXT;\nALTER TABLE pay ADD COLUMN currency TEXT DEFAULT 'INR';\nUPDATE pay SET amount2 = amount;", code=0)
        self.assertNotIn("CHECK THIS", out)

    def test_data_ranks_above_indexes_and_code(self):
        self.write("app.py", "pay.made_at\n")
        out = self.go(self.PAISE + "\nCREATE TABLE p2 (id INTEGER PRIMARY KEY, amount TEXT NOT NULL, at TEXT, paise INTEGER);\nINSERT INTO p2 SELECT * FROM pay;\nDROP TABLE pay;\nALTER TABLE p2 RENAME TO pay;", code=1)
        self.assertLess(out.index("pay.paise:"), out.index("Index on (made_at) is gone"))
        self.assertLess(out.index("Index on (made_at) is gone"), out.index("app.py:1"))

    def test_conversion_is_reported_when_the_migration_stops_early(self):
        out = self.go(self.PAISE + "\nALTER TABLE pay ADD COLUMN x TEXT NOT NULL;", code=1)
        self.assertIn("stopped before the result could be seen", out)

    def test_failure_after_a_destructive_step(self):
        steps = "DELETE FROM pay WHERE id = 1;\nCREATE UNIQUE INDEX u ON pay(made_at);"
        self.assertNotIn("half migrated", self.go(steps))  # dbmate wraps the file
        self.write("m/002.sql", steps)
        self.assertIn("002.sql:2: Nothing in this file opens a transaction", self.tool("--engine", "sqlite", "--migrations", "m"))
        self.write("m/002.sql", "BEGIN;\n" + steps + "\nCOMMIT;")
        self.assertNotIn("half migrated", self.tool("--engine", "sqlite", "--migrations", "m"))
        self.write("m/002.sql", "-- migrate:up transaction:false\n" + steps)
        self.assertIn("runs without a transaction", self.tool("--engine", "sqlite", "--migrations", "m"))

    def test_down_check_covers_rows_and_objects(self):
        self.write("m/001.sql", INIT)
        rebuild = "CREATE TABLE o2 (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, total NUMERIC(10,2));\nINSERT INTO o2 SELECT * FROM orders WHERE id > 5;\nDROP TABLE orders;\nALTER TABLE o2 RENAME TO orders;"
        self.write("m/002.sql", "-- migrate:up\nALTER TABLE users ADD COLUMN n TEXT;\nCREATE TRIGGER extra AFTER DELETE ON users BEGIN DELETE FROM log; END;\n-- migrate:down\n"
                   "DROP INDEX users_name;\nDROP TRIGGER users_ai;\nALTER TABLE users DROP COLUMN n;\n" + rebuild)
        out = self.tool("--engine", "sqlite", "--migrations", "m", code=1)
        for x in ("The down step deletes 5 of", "Foreign key (user_id) to users is gone", "Index on (name) is gone", "Trigger users_ai is gone", "leaves trigger extra behind"):
            self.assertIn(x, out)


class Library(Base):
    """A table where dates come in several formats and duplicates are deleted."""

    def setUp(self):
        super().setUp()
        self.write("m/001.sql", "CREATE TABLE members (id INTEGER PRIMARY KEY, full_name TEXT, joined TEXT, email TEXT);\n"
                   "CREATE TABLE loans (id INTEGER PRIMARY KEY, member_id INTEGER REFERENCES members(id), book TEXT);\nCREATE TABLE visits (id INTEGER PRIMARY KEY, member_id INTEGER);")
        self.write("seed.sql", "INSERT INTO members VALUES (1,'Asha Rao','2024-07-01','a@x.com'),(2,'Cher','15/08/2023','c@x.com'),(3,'Bo Li','03/02/2024','A@x.com');\n"
                   "INSERT INTO loans VALUES (1,1,'x'),(2,3,'y');\nINSERT INTO visits VALUES (7,3);")

    def go(self, up, *a, code=None):
        self.write("m/002.sql", up)
        return self.tool("--engine", "sqlite", "--migrations", "m", "--seed", "seed.sql", *a, code=code)

    def test_deleted_rows_come_first_with_their_orphans(self):
        out = self.go("ALTER TABLE members ADD COLUMN iso TEXT;\nUPDATE members SET iso = substr(joined,7,4)||'-'||substr(joined,4,2)||'-'||substr(joined,1,2);\n"
                      "DELETE FROM members WHERE id NOT IN (SELECT min(id) FROM members GROUP BY lower(email));", code=1)
        lost = section(out, "PROBLEM: DATA LOST OR WRONG")
        self.assertRegex(lost, r"^  members: \d+ of \d+ rows are gone, deleted by the migration")
        self.assertRegex(lost, r"id=3, full_name='Bo Li'[^\n]*\n\s+That leaves \d+ rows in loans whose member_id points at a deleted row\. From your seed file:\n\s+id=2, member_id=3")
        self.assertRegex(lost, r"rows in visits whose member_id[^\n]*\n\s+id=7")
        self.assertNotIn("rows now point at", out)
        self.assertRegex(out, r"foreign keys: [^\n]*The migration fails at 002\.sql:3: FOREIGN KEY constraint failed")
        self.assertIn("Foreign keys: off in the main run", out)
        self.assertIn("gave a different result", out)
        ask = section(out, REAL)
        self.assertIn("SELECT count(*) FROM members WHERE id NOT IN (SELECT min(id) FROM members GROUP BY lower(email));", ask)
        self.assertIn("SELECT count(*) FROM loans WHERE member_id IN (SELECT id FROM members WHERE", ask)

    def test_queries_run_and_only_read(self):
        out = self.go("ALTER TABLE members ADD COLUMN iso TEXT;\nUPDATE members SET iso = substr(joined,7,4)||'-'||substr(joined,4,2)||'-'||substr(joined,1,2);\nDELETE FROM members WHERE email IS NULL;", code=1)
        con = sqlite3.connect(":memory:")
        con.executescript((self.dir / "m/001.sql").read_text() + (self.dir / "seed.sql").read_text())
        lines = [x.strip() for x in section(out, REAL).splitlines() if not x.strip().startswith("--")]
        self.assertGreater(len(lines), 3)
        for x in lines:
            self.assertTrue(x.startswith("SELECT "), x)
            con.execute(x).fetchall()

    def test_seed_date_is_the_first_sample(self):
        out = self.go("ALTER TABLE members ADD COLUMN iso TEXT;\nUPDATE members SET iso = substr(joined,7,4)||'-'||substr(joined,4,2)||'-'||substr(joined,1,2);", code=1)
        bad = section(out, "PROBLEM")
        self.assertIn("such as '2024-07-01' which became '7-01-4--20'", bad)
        self.assertRegex(bad, r"old joined +new iso\n +'2024-07-01' +'7-01-4--20' +seed\n +'15/08/2023' +'2023-08-15' +seed")
        self.assertNotIn("worked back", bad)
        self.assertIn("gave the same result", out)

    def test_empty_names_and_mixed_dates(self):
        out = self.go("ALTER TABLE members ADD COLUMN last_name TEXT;\nALTER TABLE members ADD COLUMN day TEXT;\n"
                      "UPDATE members SET last_name = trim(substr(full_name, instr(full_name || ' ', ' '))), day = replace(joined, '.', '/');", code=1)
        self.assertRegex(out, r"last_name: [^\n]*became empty text, such as 'Cher'")
        self.assertRegex(out, r"members\.day: [^\n]*mix date formats")

    def test_right_date_conversion_is_quiet(self):
        iso = "CASE WHEN joined GLOB '[0-9][0-9]/[0-9][0-9]/[0-9][0-9][0-9][0-9]' THEN substr(joined,7,4)||'-'||substr(joined,4,2)||'-'||substr(joined,1,2) ELSE joined END"
        out = self.go(f"ALTER TABLE members ADD COLUMN iso TEXT;\nUPDATE members SET iso = {iso};", "--assume", "members.joined:plain", code=0)
        self.assertIn("look sound", out)


TOOL = """import os, sqlite3, sys
con = sqlite3.connect({where})
have = con.execute("PRAGMA user_version").fetchone()[0]
steps = [["CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT{extra})", "CREATE INDEX i ON users(email)"], {second}]
if sys.argv[1] == "down":
    con.execute("ALTER TABLE users DROP COLUMN nick"); con.execute("PRAGMA user_version=1")
else:
    for n in range(have, int(sys.argv[1])):
        for s in steps[n]: con.execute(s)
        con.execute(f"PRAGMA user_version={{n + 1}}")
con.commit()
"""


class Commands(Base):
    def go(self, second, *a, where="os.environ['DATABASE_URL'].replace('sqlite:///', '')", code=None, down=True, extra=""):
        self.write("mig.py", TOOL.format(where=where, second=second, extra=extra))
        return self.tool("--engine", "sqlite", "--old-cmd", f"{PY} mig.py 1", "--new-cmd", f"{PY} mig.py 2", *(["--down-cmd", f"{PY} mig.py down"] if down else []), *a, code=code)

    def test_clean_with_url_and_path(self):
        self.assertIn("No problem found", self.go("['ALTER TABLE users ADD COLUMN nick TEXT']", code=0))
        self.go("['ALTER TABLE users ADD COLUMN nick TEXT']", "--env", "DB_FILE={path}", where="os.environ['DB_FILE']", code=0)

    def test_finds_loss_and_bad_data(self):
        out = self.go("['CREATE TABLE n (id INTEGER PRIMARY KEY, email TEXT)', 'INSERT INTO n SELECT id, email FROM users', 'DROP TABLE users', 'ALTER TABLE n RENAME TO users']", code=1, down=False)
        self.assertIn("Index on (email) is gone", section(out, "PROBLEM"))
        out = self.go("['CREATE UNIQUE INDEX u ON users(email)']", code=1, down=False)
        self.assertIn("users.email:unique", section(out, "DEPENDS ON YOUR DATA"))

    def test_conversion_without_sql(self):
        out = self.go("['ALTER TABLE users ADD COLUMN nick INTEGER', 'UPDATE users SET nick = CAST(amount AS INTEGER) * 100']", code=1, down=False, extra=", amount TEXT")
        self.assertIn("look to be worked out from users.amount", section(out, "PROBLEM: DATA LOST OR WRONG"))

    def test_command_that_ignores_the_variable(self):
        real = self.dir / "app.db"
        sqlite3.connect(str(real)).close()
        out = self.go("[]", where="'other.dat'", code=2)
        self.assertIn("ANOTHER database", out)
        for where in repr(str(self.dir / "other.dat")), repr(str(self.dir)) + " + '/app' + '.db'":
            self.assertIn("a real database file changed", self.go("[]", where=where, code=2))
        self.assertIn("names a real-looking database", self.go("[]", where=repr(str(real)), code=2))

    def test_refuses_config_with_a_remote_database(self):
        self.write("alembic.ini", "sqlalchemy.url = postgresql://bob:hunter2@db.acme.io/prod\n")
        out = self.go("[]", code=2)
        self.assertIn("alembic.ini:1 names a real-looking database (db.acme.io)", out)
        self.assertNotIn("hunter2", out)


class Server:
    """A private PostgreSQL started once for the tests, when the server programs are installed."""
    dir = None

    @classmethod
    def start(cls):
        if cls.dir:
            return True
        found = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb")) or [Path(p) for p in [shutil.which("initdb")] if p]
        if not found or not shutil.which("psql"):
            return False
        cls.bin, cls.dir = found[-1].resolve().parent, tempfile.mkdtemp(prefix="pgt", dir="/dev/shm" if os.access("/dev/shm", os.W_OK) else "/tmp")
        cls.root = os.geteuid() == 0
        if cls.root:
            shutil.chown(cls.dir, "postgres")
        os.chmod(cls.dir, 0o755)
        atexit.register(cls.stop)
        cls.sh(f"{cls.bin}/initdb -D {cls.dir}/d -U postgres -A trust --no-sync")
        cls.sh(f"{cls.bin}/pg_ctl -D {cls.dir}/d -w -l {cls.dir}/log -o '-p 54329 -k {cls.dir} -c listen_addresses= -c fsync=off -c synchronous_commit=off -c full_page_writes=off -c autovacuum=off' start")
        return True

    @classmethod
    def sh(cls, cmd):
        subprocess.run(["su", "postgres", "-s", "/bin/sh", "-c", cmd] if cls.root else ["sh", "-c", cmd], check=True, cwd="/", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @classmethod
    def stop(cls):
        try:
            cls.sh(f"{cls.bin}/pg_ctl -D {cls.dir}/d -m immediate stop")
        finally:
            shutil.rmtree(cls.dir, True)


PG_INIT = """CREATE TYPE mood AS ENUM ('ok','bad');
CREATE TABLE users (id bigserial PRIMARY KEY, boss_id bigint REFERENCES users(id), email text, slug varchar(200), price numeric(8,2) CHECK (price >= 0), mood mood NOT NULL, meta jsonb NOT NULL DEFAULT '{}', at timestamptz NOT NULL DEFAULT now());
CREATE TABLE posts (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, author_id bigint, words int, body text);
CREATE INDEX posts_two ON posts(author_id, words);
"""


class Postgres(Base):
    def pg(self, up, down="", code=None, *a, init=PG_INIT):
        if not Server.start():
            self.skipTest("no PostgreSQL server programs")
        self.write("m/001.sql", init)
        self.write("m/002.sql", "-- +goose Up\n" + up + (f"\n-- +goose Down\n{down}" if down else ""))
        out = self.tool("--engine", "postgres", "--migrations", "m", "--pg-host", Server.dir, "--pg-port", "54329", "--pg-user", "postgres", *a, code=code)
        left = subprocess.run(["psql", "-h", Server.dir, "-p", "54329", "-U", "postgres", "-Atc", "SELECT count(*) FROM pg_database WHERE datname LIKE 'nobluff%'"], stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(left.strip(), "0")
        return out

    def test_safe_change_is_quiet(self):
        out = self.pg("-- +goose NO TRANSACTION\nALTER TABLE users ADD COLUMN nick text NOT NULL DEFAULT 'x';\nCREATE INDEX CONCURRENTLY i ON users(nick);\nALTER TABLE users ALTER COLUMN slug TYPE text;\n"
                      "CREATE TABLE fresh (id serial PRIMARY KEY, user_id bigint REFERENCES users(id));\nCREATE INDEX f ON fresh(user_id);",
                      "DROP TABLE fresh;\nALTER TABLE users ALTER COLUMN slug TYPE varchar(200);\nDROP INDEX i;\nALTER TABLE users DROP COLUMN nick;", 0)
        self.assertNotIn("CHECK THIS", out)
        self.assertNotIn("PROBLEM", out)

    def test_data_loss_and_locks(self):
        out = self.pg("ALTER TABLE posts ADD CONSTRAINT fk FOREIGN KEY (author_id) REFERENCES users(id);\nCREATE UNIQUE INDEX u ON users (lower(email));\nALTER TABLE users ALTER COLUMN price TYPE integer;\nALTER TABLE posts DROP COLUMN words;", code=1)
        self.assertIn("The type went from numeric(8,2) to integer", section(out, "PROBLEM"))
        data = section(out, REAL)
        self.assertIn("NOT IN (SELECT id FROM users", data)
        self.assertIn("SELECT lower(email), count(*)", data)
        check = section(out, "CHECK THIS")
        for x in ("without NOT VALID", "without CONCURRENTLY", "users: PostgreSQL rewrote this whole table", "went away with a dropped column"):
            self.assertIn(x, check)

    def test_copied_table_leaves_sequence_behind(self):
        out = self.pg("CREATE TABLE p2 (id serial PRIMARY KEY, author_id bigint, words int, body text);\nINSERT INTO p2 SELECT * FROM posts;\nDROP TABLE posts;\nALTER TABLE p2 RENAME TO posts;\nCREATE INDEX posts_two ON posts(author_id, words);", code=1)
        self.assertIn("Add a setval", section(out, "PROBLEM"))

    def test_conversion_seed_and_sequence(self):
        self.write("seed.sql", "INSERT INTO users (id, email, price, mood) VALUES (1, 'a@x', 499.50, 'ok'), (2, 'b@x', 10, 'ok'), (3, 'c@x', 20, 'ok');")
        out = self.pg("ALTER TABLE users ADD COLUMN paise int;\nUPDATE users SET paise = trunc(price)::int * 100;", "ALTER TABLE users DROP COLUMN paise;", 1, "--seed", "seed.sql")
        bad = section(out, "PROBLEM: DATA LOST OR WRONG")
        self.assertIn("'499.50' became '49900', not 49950", bad)
        self.assertIn("Your own seed rows show it too", bad)
        self.assertIn("3 from the seed", out)
        self.assertNotIn("stayed empty", out)

    def test_delete_queries(self):
        out = self.pg("DELETE FROM users a USING users b WHERE a.id > b.id AND lower(a.email) = lower(b.email) AND NOT EXISTS (SELECT 1 FROM users c WHERE c.boss_id = a.id);", code=1)
        self.assertIn("users: ", section(out, "PROBLEM: DATA LOST OR WRONG"))
        self.assertIn("SELECT count(*) FROM users a WHERE EXISTS (SELECT 1 FROM users b WHERE a.id > b.id", section(out, REAL))
        self.assertIn("PostgreSQL always enforces them", out)

    def test_refuses_to_reach_outside(self):
        for sql in ("DROP DATABASE prod;", "CREATE ROLE x;", "\\connect prod\nDROP TABLE users;"):
            self.assertIn("refused", self.pg(sql, "", 2, init="CREATE TABLE users (id int PRIMARY KEY);"))

    def test_command_mode(self):
        self.write("a.sql", PG_INIT)
        self.write("b.sql", "ALTER TABLE users ADD COLUMN age int NOT NULL;")
        if not Server.start():
            self.skipTest("no PostgreSQL server programs")
        out = self.tool("--engine", "postgres", "--old-cmd", 'psql -v ON_ERROR_STOP=1 "$DATABASE_URL" -f a.sql', "--new-cmd", 'psql -v ON_ERROR_STOP=1 "$DATABASE_URL" -f b.sql',
                        "--pg-host", Server.dir, "--pg-port", "54329", "--pg-user", "postgres", code=1)
        self.assertIn("as soon as the tables have rows", out)
        self.write("a.sql", "CREATE TABLE t (id int PRIMARY KEY, n int);\nALTER TABLE t ADD CONSTRAINT c CHECK (n < 1000000000) NOT VALID;")
        self.write("b.sql", "ALTER TABLE t VALIDATE CONSTRAINT c;")
        self.tool("--engine", "postgres", "--old-cmd", 'psql "$DATABASE_URL" -f a.sql', "--new-cmd", 'psql "$DATABASE_URL" -f b.sql', "--pg-host", Server.dir, "--pg-port", "54329", "--pg-user", "postgres", code=0)


class NoServer(Base):
    def test_remote_host_is_refused_but_locks_are_listed(self):
        self.write("m/001.sql", "CREATE TABLE a (id bigserial);")
        self.write("m/002.sql", "CREATE INDEX i ON a(id);\nALTER TABLE a ADD COLUMN t uuid DEFAULT gen_random_uuid();")
        out = self.tool("--migrations", "m", "--pg-host", "db.example.com", code=2)
        self.assertIn("not local", out) if shutil.which("psql") else self.assertIn("not installed", out)
        self.assertIn("002.sql:1: CREATE INDEX without CONCURRENTLY", out)
        self.assertIn("002.sql:2: This new column needs a different value", out)


class ReachesOnlyTheThrowaway(Base):
    go = Commands.go

    """A migration on a real database can't be undone, so every doubt must stop the run before the command starts."""
    ADD = "['ALTER TABLE users ADD COLUMN nick TEXT']"

    def setUp(self):
        super().setUp()
        self.out = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.out, True)

    def spy(self, *a, code, env=None, **k):
        """Run a clean migration whose tool also writes down the environment it was given."""
        note = self.out / "seen"
        if note.exists():
            note.unlink()
        self.write("spy.py", f"import os, pathlib\npathlib.Path({str(note)!r}).write_text(repr(sorted(os.environ.items())))\n")
        self.write("mig.py", "import spy\n" + TOOL.format(where="os.environ['DATABASE_URL'].replace('sqlite:///', '')", second=self.ADD, extra=""))
        cmds = {"old": f"{PY} mig.py 1", "new": f"{PY} mig.py 2", **k}
        text = self.tool("--engine", "sqlite", "--old-cmd", cmds["old"], "--new-cmd", cmds["new"], *a, code=code, env=env)
        self.assertEqual(note.exists(), code == 0, text)
        return text, note.read_text() if code == 0 else ""

    def test_database_settings_in_the_environment(self):
        live = {"DB_HOST": "prod.example", "DB_PASSWORD": "hunter2", "SPRING_DATASOURCE_URL": "jdbc:mysql://prod.example/x", "ORDERS_DSN_RAW": "bob:hunter2@tcp(prod.example:3306)/x"}
        for k, v in [("DB_HOST", "prod.example"), ("DB_HOST", "localhost"), ("MYSQL_HOST", "10.0.0.5"), ("GOOSE_DBSTRING", "host=prod.example user=x"), ("SPRING_DATASOURCE_URL", "jdbc:mysql://prod.example/x"),
                     ("LEGACY", "mysql://bob:hunter2@prod.example/x"), ("ORDERS", "bob:hunter2@tcp(prod.example:3306)/x"), ("RAILS_ENV", "production"), ("DJANGO_SETTINGS_MODULE", "shop.settings.prod")]:
            with self.subTest(k, v=v):
                text, _ = self.spy(code=2, env={k: v})
                self.assertIn(k, text)
                self.assertNotIn("hunter2", text)
        text, seen = self.spy("--trust-config", "--show-env", code=0, env=live)
        self.assertNotIn("prod.example", seen + text)
        self.assertNotIn("hunter2", seen + text)
        self.assertIn("DB_HOST, DB_PASSWORD", text)
        self.spy(code=0, env={"DATABASE_URL": "postgres://bob:hunter2@prod.example/x", "DB_PASSWORD": "hunter2", "PGHOST": "prod.example", "NODE_ENV": "test"})
        self.assertNotIn("prod.example", self.spy(code=0, env={"SMTP_HOST": "prod.example"})[1])
        _, seen = self.spy("--env", "DATABASE_URL={url}", "--env", "DB_FILE={path}", code=0, env={"DB_FILE": "/real.db"})
        self.assertNotIn("/real.db", seen)

    def test_options_that_would_lead_elsewhere(self):
        for a in (["--env", "DATABASE_URL=mysql://prod.example/x"], ["--env", "DATABASE_URL=postgres://prod.example/{db}"], ["--env", "DATABASE_URL", "--env", "DB_NAME=shop"], ["--keep-env", "DB_HOST"]):
            with self.subTest(a):
                self.spy("--trust-config", *a, code=2, env={"DB_HOST": "prod.example"})

    def test_settings_in_the_project(self):
        for name, text in {
                "a.py": "URL = 'mysql+pymysql://bob:hunter2@prod.example/x'", "b.go": 'dsn := "bob:hunter2@tcp(prod.example:3306)/x"', "c.py": "connect(host='prod.example', user='x', database='y')",
                "d.yml": "production:\n  adapter: mysql2\n  host: prod.example\n", "e.py": "DATABASES = {'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': 'shop'}}",
                "f.js": "module.exports = {client: 'pg', connection: {host: process.env.DB_HOST}}", "g.ini": "sqlalchemy.url = postgresql://bob:hunter2@localhost/dev", "h.ini": "[db]\ndb_host = 10.0.0.5\n",
                "i.py": f"FILE = {str(self.out / 'real.db')!r}", "j.properties": "spring.datasource.url=jdbc:mysql://db.example.com/x", "k.py": "conn = 'host=prod.example dbname=x'",
                "Makefile": "up:\n\tDATABASE_URL=postgres://localhost/dev migrate\n", "dist/l.js": "connect(process.env.db_host)", "m.sql": "\\connect shop\nDROP TABLE x;"}.items():
            with self.subTest(name):
                p = self.write(name, text + "\n")
                text, _ = self.spy(code=2)
                self.assertIn(name + ":", text)
                self.assertNotIn("hunter2", text)
                self.spy("--trust-config", code=0) if name == "a.py" else None
                p.unlink()

    def test_ordinary_projects_are_not_refused(self):
        self.write("env.py", "import os\nSQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', 'postgresql://localhost/dev')\nengine = connect(SQLALCHEMY_DATABASE_URI)\n")
        self.write("knexfile.js", "module.exports = {client: 'pg', connection: process.env.DATABASE_URL}\n")
        self.write("vite.config.js", "export default {server: {host: 'localhost', port: 3000}}\n")
        self.write("mail.py", "EMAIL_HOST = 'smtp.acme.io'\nALLOWED_HOSTS = ['acme.io']\n")
        self.write("docker-compose.yml", "services:\n  db:\n    environment:\n      POSTGRES_DB: dev\n      URL: postgres://postgres@db/dev\n")
        self.write("Makefile", "DATABASE_URL ?= postgres://localhost/dev\nSQL_FILE = x.sql\nup:\n\tpsql $${DATABASE_URL:-postgres://localhost/dev}\n")
        self.write("alembic.ini", "sqlalchemy.url = driver://user:pass@localhost/dbname\n")
        self.spy(code=0)

    def test_commands_that_lead_elsewhere(self):
        for cmd in ("DB_HOST=prod.example true", "true postgres://bob:hunter2@prod.example/x", "psql shop -f x.sql", 'psql -h localhost "$X"', "docker compose exec web migrate", "mysql shop",
                    f"cd ~/{os.path.relpath(self.dir, os.path.expanduser('~'))} && {PY} mig.py 2", f"true {self.out}/real.db"):
            with self.subTest(cmd):
                text, _ = self.spy("--trust-config", code=2, old=cmd)
                self.assertIn("It was not run", text)
                self.assertNotIn("hunter2", text)
        self.spy(code=0, old=f"cd {self.dir} && {PY} mig.py 1")  # a full path into the project means the copy

    def test_real_file_behind_a_link(self):
        real = self.out / "app.db"
        sqlite3.connect(str(real)).execute("CREATE TABLE t (a)").connection.close()
        (self.dir / "data").symlink_to(self.out)
        text = self.go(self.ADD, where="os.path.join(os.environ['DATABASE_URL'] and " + repr(str(self.out)) + ", 'app' + '.db')", code=2)
        self.assertIn("a real database file changed", text)
        self.assertIn(str(real), text)
        before = real.read_bytes()
        text = self.go(self.ADD, where="'data/app' + '.db'", code=2)
        self.assertIn("Left out 1 link that points outside the project: data", text)
        self.assertEqual(real.read_bytes(), before)

    def test_new_command_that_never_reaches_the_throwaway(self):
        self.write("mig.py", TOOL.format(where="os.environ['DATABASE_URL'].replace('sqlite:///', '')", second="[]", extra=""))
        text = self.tool("--engine", "sqlite", "--old-cmd", f"{PY} mig.py 1", "--new-cmd", "true", code=2)
        self.assertIn("changed nothing in the throwaway database", text)

    def test_left_out_variable_and_paths_in_the_environment(self):
        (self.out / "ln").symlink_to(self.dir.parent)
        linked = str(self.out / "ln" / self.dir.name)
        self.assertNotIn(linked, self.spy(code=0, env={"PWD": linked, "APP_HOME": linked, "OLDPWD": str(self.dir)})[1].replace(str(self.out / "seen"), ""))
        out = self.tool("--engine", "sqlite", "--old-cmd", f"{PY} mig.py 1", "--new-cmd", "echo no PAY_TOKEN >&2; exit 1", code=2, env={"PAY_TOKEN": "x"})
        self.assertIn("--env PAY_TOKEN=test", out)

    def test_stopped_by_a_signal(self):
        if not Server.start():
            self.skipTest("no PostgreSQL server programs")
        (self.out / "t").mkdir()
        p = subprocess.Popen([PY, str(SCRIPT), "--engine", "postgres", "--old-cmd", f'psql "$DATABASE_URL" -c "CREATE TABLE t (id int)"; touch {self.out}/up; sleep 30', "--new-cmd", "true",
                              "--pg-host", Server.dir, "--pg-port", "54329", "--pg-user", "postgres"], cwd=self.dir, env={**os.environ, "TMPDIR": str(self.out / "t")}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while p.poll() is None and not (self.out / "up").exists():
            time.sleep(0.05)
        p.terminate()
        self.assertEqual(p.wait(15), 2)
        self.assertEqual(os.listdir(self.out / "t"), [])
        left = subprocess.run(["psql", "-h", Server.dir, "-p", "54329", "-U", "postgres", "-Atc", "SELECT count(*) FROM pg_database WHERE datname LIKE 'nobluff%'"], stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(left.strip(), "0")

    def test_env_file_and_size(self):
        self.write(".env", "DB_HOST=prod.example\n")
        self.assertIn("may hold secrets: .env (", self.spy(code=0)[0])
        self.assertIn(".env:1", self.spy("--with-env-file", code=2)[0])
        with open(str(self.dir / "film"), "wb") as f:
            f.truncate(3 << 30)
        self.assertIn("3.0 GB", self.spy(code=2)[0])


if __name__ == "__main__":
    unittest.main()
