#!/usr/bin/env python3
"""Try a database migration on a throwaway database full of awkward data, and list what it breaks.

SQL files:   migcheck.py --engine sqlite --migrations db/migrations [--new 005_x.sql | --base main]
Any tool:    migcheck.py --engine postgres --old-cmd "alembic upgrade abc123" --new-cmd "alembic upgrade def456" --down-cmd "alembic downgrade abc123"

Commands run in a temporary copy of the project, with the throwaway database in DATABASE_URL (change it with --env).
Exit 0: nothing wrong found. 1: problem found. 2: could not check. Standard library only.
"""
import argparse
import functools
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

TRACKING = {"schema_migrations", "goose_db_version", "gorp_migrations", "alembic_version", "django_migrations", "_prisma_migrations", "knex_migrations",
            "knex_migrations_lock", "flyway_schema_history", "__drizzle_migrations", "__diesel_schema_migrations", "_sqlx_migrations", "pgmigrations", "migrations"}
SKIP_DIRS = {".git", ".nobluff", "__pycache__", "node_modules", "dist", "build", "target", ".tox", ".next", "vendor"}
NAME = r'(?:(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+)(?:\s*\.\s*(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+))?)'
VOLATILE = r"\b(random|gen_random_uuid|uuid_generate_v\w+|uuidv\w+|clock_timestamp|timeofday|nextval)\s*\("
ENV_ERRORS = r'role "[^"]*" does not exist|extension "[^"]*" is not available|could not open extension control|permission denied|must be superuser|no such (function|module|collation)|not authorized'


class CannotCheck(Exception):
    pass


# ---------- reading SQL ----------

class Stmt:
    """One statement. `clean` has no comments. `mask` also has string contents blanked."""

    def __init__(self, raw, clean, mask, line, end, file=""):
        self.raw, self.clean, self.mask, self.line, self.end, self.file = raw, clean, " ".join(mask.split()), line, end, file

    def where(self):
        return f"{self.file}:{self.line}"


def split(sql, file="", first=1):
    out, i, n, start, clean, mask = [], 0, len(sql), 0, [], []

    def put(text, hidden=None):
        clean.append(text)
        mask.append(text if hidden is None else hidden)

    def close(end):
        nonlocal start, clean, mask
        c = "".join(clean)
        if c.strip(" \t\r\n;"):
            lead = start + len(sql[start:end]) - len(sql[start:end].lstrip())
            body = re.search(r"\S", c)
            at = first + sql.count("\n", 0, lead)
            skipped = c[:body.start()].count("\n") if body else 0
            at = max(at, first + sql.count("\n", 0, start) + skipped)
            out.append(Stmt(sql[start:end], c.strip(), "".join(mask), at, first + sql.count("\n", 0, end), file))
        start, clean, mask = end, [], []

    while i < n:
        two, c = sql[i:i + 2], sql[i]
        if two == "--":
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif two == "/*":
            depth, j = 1, i + 2
            while j < n and depth:
                if sql[j:j + 2] in ("/*", "*/"):
                    depth += 1 if sql[j] == "/" else -1
                    j += 1
                j += 1
            put(" " + "\n" * sql.count("\n", i, j))
            i = j
        elif c == "'":
            esc = i and sql[i - 1] in "eE" and not re.match(r"\w", sql[i - 2:i - 1] or " ")
            j = i + 1
            while j < n:
                if esc and sql[j] == "\\":
                    j += 1
                elif sql[j] == "'":
                    if sql[j + 1:j + 2] != "'":
                        break
                    j += 1
                j += 1
            put(sql[i:j + 1], "''")
            i = j + 1
        elif c in '"`':
            j = sql.find(c, i + 1)
            j = n if j < 0 else j
            put(sql[i:j + 1])
            i = j + 1
        elif c == "$" and re.match(r"\$(\w*)\$", sql[i:i + 70]) and not re.match(r"\w", sql[i - 1:i] or " "):
            tag = re.match(r"\$(\w*)\$", sql[i:i + 70]).group(0)
            j = sql.find(tag, i + len(tag))
            j = n if j < 0 else j + len(tag)
            put(sql[i:j], "$$")
            i = j
        elif c == ";":
            put(c)
            i += 1
            if re.match(r"\s*copy\b.*\bfrom\s+stdin\b", "".join(mask), re.I | re.S):
                m = re.compile(r"^\\\.\s*$", re.M).search(sql, i)
                i = m.end() if m else n
            close(i)
        else:
            put(c)
            i += 1
    close(n)
    return out


def bare(name):
    parts = re.findall(r'"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+', name)
    parts = [p.strip('"`[]').lower() for p in parts]
    if len(parts) == 2 and parts[0] in ("public", "main", "dbo"):
        parts = parts[1:]
    return ".".join(parts)


class Migration:
    def __init__(self, name, up, down="", notx=False, down_first=1):
        self.name, self.notx = name, notx
        self.up = split(up, name)
        self.down = split(down, name if down_first > 1 or not down else name + " (down)", down_first)
        self.up_text, self.down_text = up, down
        self.wrapped = not notx and bool(re.search(r"^\s*--\s*(migrate:up|\+goose up|\+migrate up)\b", up, re.I | re.M))


UP_MARK = re.compile(r"^\s*--+\s*(?:migrate:up|\+goose up|\+migrate up|up migration|up)\b(.*)$", re.I)
DOWN_MARK = re.compile(r"^\s*--+\s*(?:migrate:down|\+goose down|\+migrate down|down migration|down|//@undo|@undo)\b(.*)$", re.I)
NOTX = re.compile(r"^\s*--.*(transaction:\s*false|\+goose no transaction|notransaction|no-transaction)", re.I | re.M)


def sections(text):
    """Split one file into its up and down parts. Returns (up, down, line of down)."""
    lines = text.splitlines()
    up_at = next((i for i, x in enumerate(lines) if UP_MARK.match(x)), None)
    down_at = next((i for i, x in enumerate(lines) if DOWN_MARK.match(x)), None)
    if down_at is None:
        return text, "", 1
    if up_at is not None and up_at > down_at:
        return "\n" * up_at + "\n".join(lines[up_at:]), "\n".join(lines[down_at:up_at]), down_at + 1
    return "\n".join(lines[:down_at]), "\n".join(lines[down_at:]), down_at + 1


def version(name):
    m = re.match(r"[vVuU]?(\d+(?:[._]\d+)*)", name)
    if not m:
        return None
    parts = re.split(r"[._]", m.group(1))
    return tuple(int(x) for x in parts) if name[0] in "vVuU" else (int(parts[0]),)


def read(path):
    try:
        text = path.read_text(encoding="utf-8-sig")
        return re.sub(r"^\\(un)?restrict\b.*$", "", text, flags=re.M)  # written by newer pg_dump versions
    except (OSError, UnicodeDecodeError) as e:
        raise CannotCheck(f"cannot read {path}: {e}")


def load_dir(folder):
    if not folder.is_dir():
        raise CannotCheck(f"no such migrations folder: {folder}")
    found, downs = {}, {}
    for p in sorted(folder.iterdir()):
        if p.is_dir():
            for f in ("up.sql", "migration.sql"):
                if (p / f).is_file():
                    found[p.name] = read(p / f)
                    if (p / "down.sql").is_file():
                        downs[p.name] = read(p / "down.sql")
        elif p.suffix == ".sql":
            m = re.match(r"(.+?)[._-](up|down)\.sql$", p.name, re.I)
            if m:
                (found if m.group(2).lower() == "up" else downs)[m.group(1)] = read(p)
            elif re.match(r"U\d", p.name) and "__" in p.name:
                downs[version(p.name)] = read(p)
            else:
                found[p.name] = read(p)
    if not found:
        raise CannotCheck(f"no .sql migrations in {folder}; for other tools use --old-cmd and --new-cmd")
    out = []
    for name, text in found.items():
        up, down, first = sections(text)
        if name in downs or (name[0] == "V" and version(name) in downs):
            down, first = downs.get(name, downs.get(version(name))), 1
        m = Migration(name, up, down, bool(NOTX.search(text)), first)
        if name in downs:
            m.notx_down = bool(NOTX.search(down))
        if not m.up and name != sorted(found)[-1]:
            continue
        out.append(m)
    if all(version(m.name) for m in out):
        out.sort(key=lambda m: (version(m.name), m.name))
    else:
        out.sort(key=lambda m: (m.name.startswith("R__"), m.name))
    return out


def git(*a, cwd="."):
    try:
        r = subprocess.run(["git", *a], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def need_ref(ref, folder):
    if git("rev-parse", "--git-dir", cwd=folder) is None:
        raise CannotCheck(f"--base {ref}: {folder} is not in a git repository")
    if git("rev-parse", "--verify", "--quiet", ref + "^{commit}", cwd=folder) is None:
        raise CannotCheck(f"--base {ref}: no such git ref here; look at 'git branch -a', and fetch it if it only exists on the server")


def choose_new(folder, migs, wanted, base):
    """Return (names of new migrations, how they were chosen, names edited since base)."""
    names = [m.name for m in migs]

    def owner(path):
        parts = Path(path).name, Path(path).parent.name
        stem = re.sub(r"[._-](up|down)\.sql$", "", parts[0], flags=re.I)
        return next((x for x in (parts[0], stem, parts[1]) if x in names), None)

    if wanted:
        got = []
        for w in wanted:
            hit = owner(w) or next((x for x in names if x.startswith(w)), None)
            if not hit:
                raise CannotCheck(f"--new {w} is not in {folder}")
            got.append(hit)
        return got, "--new", []
    if base:
        listed = git("ls-tree", "-r", "--name-only", base, "--", ".", cwd=folder)
        if listed is None:
            raise CannotCheck(f"git cannot list {folder} at {base}")
        old = {owner(x) for x in listed.splitlines()}
        new = [x for x in names if x not in old]
        if not new:
            raise CannotCheck(f"no migration in {folder} is new since {base}; name one with --new")
        changed = {owner(x) for x in (git("diff", "--name-only", base, "--", ".", cwd=folder) or "").splitlines()}
        return new, f"not in {base}", [x for x in names if x in changed and x in old]
    status = git("status", "--porcelain", "-uall", "--", ".", cwd=folder) or ""
    new = {owner(x[3:].strip('"')) for x in status.splitlines() if x[:2] in ("??", "A ", "AM")} - {None}
    if new and len(new) < len(names):
        return [x for x in names if x in new], "not committed yet", []
    return names[-1:], "the last one", []


def guess_engine(migs):
    text = "\n".join(s.mask for m in migs for s in m.up + m.down)
    if re.search(r"\bauto_increment\b|\bengine\s*=\s*\w+", text, re.I):
        raise CannotCheck("these look like MySQL migrations; only SQLite and PostgreSQL are supported")
    pg = re.search(r"\b(big|small)?serial\b|\bjsonb\b|\btimestamptz\b|\bconcurrently\b|::\s*\w|\bplpgsql\b|\bbytea\b|\balter\s+column\b|\bnot\s+valid\b|\bcreate\s+(extension|type)\b|\badd\s+constraint\b|\bgen_random_uuid\b|\bas\s+identity\b", text, re.I)
    lite = re.search(r"\bautoincrement\b|\bpragma\b|\bwithout\s+rowid\b|\bstrftime\s*\(|\bsqlite_\w+", text, re.I)
    if bool(pg) == bool(lite):
        raise CannotCheck("cannot tell which database this is for; pass --engine sqlite or --engine postgres")
    return "postgres" if pg else "sqlite"


# ---------- schema model ----------

def squash(text):
    text = re.sub(r"::\s*(?:character varying|double precision|timestamp with(?:out)? time zone|time with(?:out)? time zone|[\w.\"]+)(?:\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\))?(?:\[\])*", "", text or "")
    parts = re.split(r"('(?:[^']|'')*')", text)
    return "".join(p if i % 2 else re.sub(r'[\s()"`\[\]]+', "", p).lower() for i, p in enumerate(parts))


def words(text):
    return {w.lower() for w in re.findall(r"[\w$]+", text or "")}


class Col:
    def __init__(self, name, type="", notnull=False, default=None, auto=False, generated=False, labels=None, seq=None):
        self.name, self.type, self.notnull, self.default = name, type or "", bool(notnull), default
        self.auto, self.generated, self.labels, self.seq = auto, generated, labels, seq
        self.looks = None  # what the seed values look like


class Table:
    def __init__(self, name, sql_name):
        self.name, self.sql_name = name, sql_name
        self.cols, self.pk, self.indexes, self.fks, self.checks, self.triggers = {}, [], [], [], [], {}
        self.mine = set()  # id() of the rows that came from the seed file
        self.autoinc, self.oid, self.node, self.rows, self.readable = False, None, None, [], True


class Schema:
    def __init__(self):
        self.tables, self.views, self.broken = {}, {}, {}


def qi(name):
    return '"' + name.replace('"', '""') + '"'


def balanced(text, at):
    depth = 0
    for j in range(at, len(text)):
        depth += {"(": 1, ")": -1}.get(text[j], 0)
        if not depth:
            return text[at + 1:j]
    return text[at + 1:]


class Failure:
    def __init__(self, text, stmt=None, atomic=True):
        self.text, self.stmt, self.atomic = text.strip(), stmt, atomic


def own_transaction(stmts):
    return any(re.match(r"(begin|start transaction|commit)\b", s.mask, re.I) for s in stmts)


# ---------- SQLite ----------

class Lite:
    kind = "sqlite"

    def __init__(self, box, timeout):
        self.box, self.timeout, self.count = box, timeout, 0
        self.label = f"SQLite {sqlite3.sqlite_version}"

    def new(self):
        self.count += 1
        return str(self.box / f"scratch{self.count}.db")

    def clone(self, src):
        dst = self.new()
        a, b = sqlite3.connect(src), sqlite3.connect(dst)
        a.backup(b)
        a.close()
        b.close()
        return dst

    def drop(self, path):
        for end in ("", "-wal", "-shm", "-journal"):
            if os.path.exists(path + end):
                os.unlink(path + end)

    def open(self, path):
        c = sqlite3.connect(path, isolation_level=None, timeout=5)
        c.text_factory = lambda b: b.decode("utf-8", "surrogateescape")
        deadline = time.monotonic() + self.timeout
        c.set_progress_handler(lambda: time.monotonic() > deadline, 50000)
        # ATTACH and VACUUM INTO could reach a real file.
        c.set_authorizer(lambda op, a, b, d, e: sqlite3.SQLITE_DENY if op == 24 and a not in ("", None) else sqlite3.SQLITE_OK)
        c.execute("PRAGMA synchronous=OFF")
        return c

    def group(self, stmts):
        """Join pieces of CREATE TRIGGER bodies that were split on their inner semicolons."""
        held = None
        for s in stmts:
            held = s if held is None else Stmt(held.raw + s.raw, held.clean + "\n" + s.clean, held.mask + " " + s.mask, held.line, s.end, s.file)
            done = held.raw if held.clean.endswith(";") else held.raw + "\n;"
            if sqlite3.complete_statement(done):
                yield held
                held = None
        if held:
            yield held

    def run(self, path, stmts, notx=False, fk=False):
        stmts = list(self.group(stmts))
        wrap = not notx and not own_transaction(stmts)
        c = self.open(path)
        try:
            c.execute(f"PRAGMA foreign_keys={'ON' if fk else 'OFF'}")
            if wrap:
                c.execute("BEGIN")
            for s in stmts:
                try:
                    c.execute(s.raw).fetchall()
                except sqlite3.Error as e:
                    if "interrupted" in str(e):
                        raise CannotCheck(f"{s.where()} took more than {self.timeout}s")
                    if "not authorized" in str(e):
                        raise CannotCheck(f"{s.where()} opens another database file; refused")
                    return Failure(str(e), s, wrap)
                except sqlite3.Warning as e:
                    return Failure(str(e), s, wrap)
            if c.in_transaction:
                try:
                    c.execute("COMMIT")
                except sqlite3.Error as e:
                    return Failure(f"{e} at COMMIT", stmts[-1] if stmts else None, wrap)
        finally:
            c.close()

    def insert(self, path, inserts):
        c, first = self.open(path), None
        c.execute("BEGIN")
        for s in inserts:
            try:
                c.execute(s)
            except sqlite3.Error as e:
                first = first or str(e)
        c.execute("COMMIT")
        c.close()
        return first

    def values(self, path, table, cols):
        c = self.open(path)
        try:
            return [tuple(r) for r in c.execute(f"SELECT {', '.join(map(qi, cols))} FROM {table.sql_name}")]
        finally:
            c.close()

    def literal(self, v):
        if v is None:
            return "NULL"
        if isinstance(v, (bool, int, float, Decimal)):
            return str(int(v)) if isinstance(v, bool) else str(v)
        if isinstance(v, bytes):
            return "X'" + v.hex() + "'"
        return "'" + v.replace("'", "''") + "'"

    def read(self, path):
        c, out = self.open(path), Schema()
        try:
            master = c.execute("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            virtual = [n for t, n, _, s in master if t == "table" and re.match(r"\s*create\s+virtual", s or "", re.I)]
            for kind, name, _, sql in master:
                if kind == "view":
                    out.views[name] = sql
                    err = self.probe(c, f"SELECT * FROM {qi(name)} LIMIT 0")
                    if err:
                        out.broken[f"view {name}"] = err
                if kind != "table" or name.lower() in TRACKING or name in virtual or any(name.startswith(v + "_") for v in virtual):
                    continue
                t = out.tables[name.lower()] = Table(name.lower(), qi(name))
                stripped = " ".join(s.clean for s in split(sql))
                t.autoinc = bool(re.search(r"\bautoincrement\b", stripped, re.I))
                t.checks = [balanced(stripped, m.end() - 1) for m in re.finditer(r"\bcheck\s*\(", stripped, re.I)]
                info = c.execute(f"PRAGMA table_xinfo({qi(name)})").fetchall()
                t.pk = [r[1].lower() for r in sorted(info, key=lambda r: r[5]) if r[5]]
                for _, col, typ, nn, dflt, pk, hidden in info:
                    alias = pk and len(t.pk) == 1 and typ.upper() == "INTEGER" and not re.search(r"without\s+rowid", stripped, re.I)
                    t.cols[col.lower()] = Col(col, typ, nn or alias, None if dflt and dflt.upper() == "NULL" else dflt, auto=bool(alias), generated=hidden in (2, 3))
                for row in c.execute(f"PRAGMA index_list({qi(name)})").fetchall():
                    iname, unique, origin = row[1], bool(row[2]), row[3]
                    if origin == "pk":
                        continue
                    isql = next((s for k, n, _, s in master if k == "index" and n == iname), None)
                    parts = [r for r in c.execute(f"PRAGMA index_xinfo({qi(iname)})") if r[5]]
                    if any(r[1] == -2 for r in parts):
                        body = balanced(isql, isql.index("(", re.search(r"\bon\b", isql, re.I).end()))
                    else:
                        body = ", ".join(r[2] + (" DESC" if r[3] else "") + (f" COLLATE {r[4]}" if r[4] != "BINARY" else "") for r in parts)
                    where = re.search(r"\)\s*where\b(.*)$", isql or "", re.I | re.S)
                    t.indexes.append({"name": iname if isql else None, "unique": unique, "body": body + (" WHERE " + where.group(1) if where else ""),
                                      "cols": [r[2].lower() for r in parts if r[2]]})
                fks = {}
                for r in c.execute(f"PRAGMA foreign_key_list({qi(name)})"):
                    fks.setdefault(r[0], []).append(r)
                for rows in fks.values():
                    rows.sort(key=lambda r: r[1])
                    t.fks.append({"cols": [r[3].lower() for r in rows], "ref": rows[0][2].lower(), "refcols": [r[4].lower() for r in rows if r[4]],
                                  "rule": f"delete {rows[0][6]}, update {rows[0][5]}", "name": None})
                t.triggers = {n: s for k, n, on, s in master if k == "trigger" and on.lower() == name.lower()}
                for r in c.execute(f"SELECT * FROM {qi(name)}"):
                    t.rows.append(dict(zip(t.cols, r)))
                c.execute("PRAGMA foreign_keys=ON")
                for verb, probe in (("INSERT", f"INSERT INTO {qi(name)} DEFAULT VALUES"), ("DELETE", f"DELETE FROM {qi(name)}"),
                                    ("UPDATE", f"UPDATE {qi(name)} SET " + ", ".join(f"{qi(x.name)}={qi(x.name)}" for x in t.cols.values() if not x.generated))):
                    err = self.probe(c, "EXPLAIN " + probe)
                    if err:
                        out.broken[f"{verb} on {name}"] = err
                c.execute("PRAGMA foreign_keys=OFF")
            for t in out.tables.values():
                for f in t.fks:
                    if not f["refcols"] and f["ref"] in out.tables:
                        f["refcols"] = list(out.tables[f["ref"]].pk)
        finally:
            c.close()
        return out

    @staticmethod
    def probe(c, sql):
        try:
            c.execute(sql).fetchall()
        except sqlite3.Error as e:
            return str(e)

    def after_seed(self, path, schema):
        pass

    def asks(self, path, sql):
        c = self.open(path)
        try:
            c.execute("PRAGMA query_only=ON")
            return not self.probe(c, sql)
        finally:
            c.close()

    def orphans(self, path):
        c = self.open(path)
        try:
            fks, out = {}, Counter()
            for table, _, parent, fid in c.execute("PRAGMA foreign_key_check").fetchall():
                key = (table, fid)
                if key not in fks:
                    fks[key] = tuple(r[3].lower() for r in c.execute(f"PRAGMA foreign_key_list({qi(table)})").fetchall() if r[0] == fid)
                out[table.lower(), fks[key], parent.lower()] += 1
            return out
        except sqlite3.Error:
            return Counter()  # a dangling reference; reported by the probes
        finally:
            c.close()

    def mark(self, path):
        """Differs once anything has been written, even only a version number."""
        return [Path(path + x).read_bytes() if os.path.exists(path + x) else b"" for x in ("", "-wal")]

    def fields(self, path):
        return {"path": path, "db": path, "url": "sqlite:///" + path}

    def close(self):
        pass


# ---------- PostgreSQL ----------

PG_READ = r"""
SELECT 'T'||json_build_array(c.oid::int8, n.nspname, c.relname, pg_relation_filenode(c.oid)::int8) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE @OURS@ AND c.relkind IN ('r','p') ORDER BY c.oid;
SELECT 'C'||json_build_array(c.oid::int8, a.attname, format_type(a.atttypid,a.atttypmod), a.attnotnull, pg_get_expr(d.adbin,d.adrelid), a.attidentity::text, a.attgenerated::text,
  CASE t.typtype WHEN 'e' THEN (SELECT json_agg(enumlabel ORDER BY enumsortorder) FROM pg_enum WHERE enumtypid=t.oid) END, CASE t.typtype WHEN 'd' THEN format_type(t.typbasetype,t.typtypmod) END,
  coalesce(pg_get_serial_sequence(quote_ident(n.nspname)||'.'||quote_ident(c.relname), a.attname), substring(pg_get_expr(d.adbin,d.adrelid) from 'nextval\(''([^'']+)''')))
  FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_type t ON t.oid=a.atttypid LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
  WHERE @OURS@ AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.oid, a.attnum;
SELECT 'K'||json_build_array(c.oid::int8, k.contype::text, k.conname, (SELECT json_agg(a.attname ORDER BY x.o) FROM unnest(k.conkey) WITH ORDINALITY x(n,o) JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attnum=x.n),
  k.confrelid::int8, (SELECT json_agg(a.attname ORDER BY x.o) FROM unnest(k.confkey) WITH ORDINALITY x(n,o) JOIN pg_attribute a ON a.attrelid=k.confrelid AND a.attnum=x.n), k.confdeltype::text, k.confupdtype::text, pg_get_constraintdef(k.oid))
  FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE @OURS@ AND k.contype IN ('p','f','c') ORDER BY k.oid;
SELECT 'I'||json_build_array(i.indrelid::int8, ic.relname, i.indisunique, pg_get_indexdef(i.indexrelid)) FROM pg_index i JOIN pg_class ic ON ic.oid=i.indexrelid JOIN pg_class c ON c.oid=i.indrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE @OURS@ AND NOT i.indisprimary ORDER BY ic.oid;
SELECT 'G'||json_build_array(t.tgrelid::int8, t.tgname, pg_get_triggerdef(t.oid)) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE @OURS@ AND NOT t.tgisinternal;
SELECT 'V'||json_build_array(n.nspname, c.relname, pg_get_viewdef(c.oid)) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE @OURS@ AND c.relkind IN ('v','m');
""".replace("@OURS@", "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND NOT c.relispartition AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.classid='pg_class'::regclass AND e.objid=c.oid AND e.deptype='e')")

OUTSIDE = re.compile(r"^\s*((create|alter|drop)\s+(role|user(?!\s+mapping)|group|database|tablespace|server|subscription)\b|alter\s+system\b|(reassign|drop)\s+owned\b|copy\b.*\b(program\b|(from|to)\s+''))|\bdblink\w*\s*\(", re.I)


class Pg:
    kind = "postgres"

    def __init__(self, safe, box, timeout, host, port, user):
        self.safe, self.box, self.timeout, self.made = safe, box, timeout, []
        for tool in ("psql", "createdb", "dropdb"):
            if not shutil.which(tool):
                raise CannotCheck(f"{tool} is not installed; the PostgreSQL check needs psql, createdb and dropdb")
        self.env = {k: v for k, v in os.environ.items() if k not in ("PGSERVICE", "PGSERVICEFILE", "PGHOSTADDR", "PGDATABASE", "PGOPTIONS", "PGHOST")}
        self.host = host or os.environ.get("PGHOST", "")
        if not (self.host.startswith("/") or self.host in ("", "localhost", "127.0.0.1", "::1")):
            raise CannotCheck(f"PostgreSQL host {self.host} is not local; start a local server and pass --pg-host localhost")
        if self.host:
            self.env["PGHOST"] = self.host
        if port:
            self.env["PGPORT"] = str(port)
        if user:
            self.env["PGUSER"] = user
        self.env["PGOPTIONS"] = f"-c statement_timeout={int(timeout * 1000)} -c client_min_messages=error -c timezone=UTC"
        self.env.setdefault("PGCONNECT_TIMEOUT", "5")
        code, out, err = self.psql("postgres", "SELECT version(), current_user, current_setting('port'), current_setting('unix_socket_directories');")
        if code:
            raise CannotCheck("cannot reach a local PostgreSQL server: " + (err.strip().splitlines() or ["no answer"])[-1])
        full, self.user, self.port, sockets = out.strip().split("|")
        self.socket = sockets.split(",")[0].strip()
        self.label = " ".join(full.split()[:2])
        if int(re.search(r"\d+", full).group()) < 12:
            raise CannotCheck(f"{self.label} is too old; 12 or later is needed")

    def psql(self, db, sql=None, file=None, stop=True, one=False):
        cmd = ["psql", "-X", "-q", "-A", "-t", "-w", "-v", f"ON_ERROR_STOP={int(stop)}", "-d", db] + (["-1"] if one else []) + ["-f", file or "-"]
        p = self.safe.start(cmd, self.box, self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:  # there are many of these calls, and communicate() returns sooner than a wait with a timeout
            out, err = p.communicate((sql or "").encode("utf-8"), timeout=self.timeout + 5)
        except subprocess.TimeoutExpired:
            raise CannotCheck(f"psql took more than {self.timeout}s")
        finally:
            self.safe.stop(p)
        return p.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def create(self, template=None):
        name = f"nobluff_mig_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.made.append(name)
        r = subprocess.run(["createdb", "-w", "--maintenance-db=postgres", "-T", template or "template1", name], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if r.returncode:
            raise CannotCheck("cannot create a throwaway database: " + r.stderr.decode("utf-8", "replace").strip())
        return name

    new = create

    def clone(self, src):
        return self.create(src)

    def drop(self, name):
        if name not in self.made:
            return
        for extra in (["--force"], []):  # --force needs a version 13 server
            r = subprocess.run(["dropdb", "-w", "--if-exists", "--maintenance-db=postgres", *extra, name], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if r.returncode == 0:
                self.made.remove(name)
                return
        print(f"warning: could not drop throwaway database {name}; drop it by hand: {r.stderr.decode('utf-8', 'replace').strip()}", file=sys.stderr)

    def close(self):
        for name in list(self.made):
            self.drop(name)

    def run(self, db, stmts, notx=False, fk=False):
        if not stmts:
            return
        for s in stmts:
            if OUTSIDE.search(s.mask) or re.search(r"\balter\s+system\b|\bdblink\w*\s*\(", s.clean, re.I):
                raise CannotCheck(f"{s.where()} reaches outside the throwaway database; refused: {s.mask[:80]}")
            if "\\" in re.sub(r'"[^"]*"', "", s.mask):
                raise CannotCheck(f"{s.where()} has a psql backslash command; refused, because it could connect elsewhere")
        text, line = "", 1
        for s in stmts:
            lead = s.end - s.raw.count("\n")
            text += "\n" * max(0, lead - line) + s.raw + ("" if s.raw.rstrip().endswith((";", "\\.")) else ";")
            line = max(line, lead) + s.raw.count("\n")
        path = self.box / "step.sql"
        path.write_text(text + "\n", encoding="utf-8")
        wrap = not notx and not own_transaction(stmts)
        code, _, err = self.psql(db, file=str(path), one=wrap)
        if code == 0:
            return
        if "statement timeout" in err:
            raise CannotCheck(f"a statement in {stmts[0].file} took more than {self.timeout}s")
        m = re.search(r"step\.sql:(\d+): ", err)
        at = int(m.group(1)) if m else 0
        stmt = next((s for s in stmts if s.line <= at <= s.end), None)
        return Failure(re.sub(r"psql:\S+?step\.sql:\d+: ", "", err), stmt, wrap)

    def insert(self, db, inserts):
        _, _, err = self.psql(db, "SET synchronous_commit=off;\n" + ";\n".join(inserts) + ";\n", stop=False)
        m = re.search(r"ERROR:\s*(.+)", err)
        return m.group(1) if m else None

    def values(self, db, table, cols):
        _, out, _ = self.psql(db, f"SELECT json_build_array({', '.join(qi(c) + '::text' for c in cols)}) FROM {table.sql_name};")
        return [tuple(json.loads(x)) for x in out.splitlines() if x]

    def literal(self, v):
        if v is None:
            return "NULL"
        if isinstance(v, bytes):
            return "'\\x" + v.hex() + "'"
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        return "'" + str(v).replace("'", "''") + "'"

    def read(self, db):
        code, out, err = self.psql(db, PG_READ)
        if code:
            raise CannotCheck("cannot read the schema: " + err.strip())
        s, by = Schema(), {}
        short = lambda ns, n: n if ns == "public" else f"{ns}.{n}"
        for row in out.splitlines():
            if not row:
                continue
            kind, r = row[0], json.loads(row[1:])
            if kind == "V":
                s.views[short(r[0], r[1])] = r[2]
            elif kind == "T":
                if r[2].lower() not in TRACKING:
                    t = by[r[0]] = s.tables[short(r[1], r[2]).lower()] = Table(short(r[1], r[2]).lower(), qi(r[1]) + "." + qi(r[2]))
                    t.oid, t.node = r[0], r[3]
            elif r[0] not in by:
                continue
            elif kind == "C":
                _, name, typ, nn, dflt, ident, gen, labels, domain, seq = r
                by[r[0]].cols[name.lower()] = Col(name, domain or typ, nn, dflt, auto=bool(ident) or bool(dflt and "nextval(" in dflt), generated=bool(gen), labels=labels, seq=seq)
            elif kind == "K":
                t, cols = by[r[0]], [c.lower() for c in r[3] or []]
                if r[1] == "p":
                    t.pk = cols
                elif r[1] == "c":
                    t.checks.append(re.sub(r"^CHECK\s*|\s*NOT VALID$", "", r[8]))
                elif r[4] in by:
                    rules = {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}
                    t.fks.append({"cols": cols, "ref": by[r[4]].name, "refcols": [c.lower() for c in r[5]], "rule": f"delete {rules[r[6]]}, update {rules[r[7]]}", "name": r[2]})
            elif kind == "I":
                body = r[3].split(" USING ", 1)[1]
                by[r[0]].indexes.append({"name": r[1], "unique": r[2], "body": re.sub(r"^btree ", "", body), "cols": [c for c in by[r[0]].cols if c in words(body)]})
            elif kind == "G":
                by[r[0]].triggers[r[1]] = r[2]
        tables = list(s.tables.values())
        code, out, err = self.psql(db, "".join(f"SELECT '{i} '||json_build_array({', '.join(qi(c.name) + '::text' for c in t.cols.values())}) FROM {t.sql_name};\n" for i, t in enumerate(tables) if t.cols and len(t.cols) <= 100))
        if code:
            raise CannotCheck("cannot read the data: " + err.strip())
        for row in out.split("\n"):
            if row:
                i, _, body = row.partition(" ")
                tables[int(i)].rows.append(dict(zip(tables[int(i)].cols, json.loads(body))))
        for t in tables:
            t.readable = len(t.cols) <= 100
            for c in t.cols.values():
                if c.seq:
                    c.seqname = c.seq
                    _, out, _ = self.psql(db, f"SELECT pg_sequence_last_value({self.literal(c.seq)}::regclass);")
                    c.seq = int(out.strip() or 0)
        return s

    def asks(self, db, sql):
        return self.psql(db, "BEGIN READ ONLY; " + sql + " ROLLBACK;")[0] == 0

    def after_seed(self, db, schema):
        """Seed files set ids by hand; move the sequences past them so more rows can be added."""
        for t in schema.tables.values():
            for c in t.cols.values():
                top = max((int(number(r[c.name.lower()]) or 0) for r in t.rows), default=0) if c.seq is not None else 0
                if top > (c.seq or 0):
                    self.psql(db, f"SELECT setval({self.literal(c.seqname)}::regclass, {top});")

    def orphans(self, db):
        return Counter()  # PostgreSQL refuses them itself

    def mark(self, db):
        """Differs once anything has been written, even only a row in the tool's own table."""
        ours = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"
        code, out, err = self.psql(db, f"SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind IN ('r','m') AND {ours} ORDER BY 1;")
        names = ["pg_catalog." + t for t in ("pg_class", "pg_attribute", "pg_constraint", "pg_index", "pg_proc", "pg_type", "pg_trigger", "pg_description", "pg_namespace", "pg_extension", "pg_policy", "pg_enum")] + out.split("\n")
        code2, out, err2 = self.psql(db, "".join(f"SELECT count(*), sum(hashtext(xmin::text || ctid::text)::bigint) FROM {t};\n" for t in names if t))
        if code or code2:
            raise CannotCheck("cannot read the throwaway database: " + (err or err2).strip())
        return names, out

    def fields(self, db):
        host = self.host or self.socket
        if host.startswith("/"):
            url = f"postgresql://{self.user}@/{db}?host={host}&port={self.port}"
        else:
            url = f"postgresql://{self.user}@{'[::1]' if host == '::1' else host}:{self.port}/{db}"
        return {"path": db, "db": db, "url": url, "host": host, "port": self.port, "user": self.user}


# ---------- made-up data ----------

LONG = "long text " * 30
NO_TYPE = "untyped"
MISSING = {"int": 99999999, "uuid": "ffffffff-0000-4000-8000-000000000000"}


DATEISH = re.compile(r"_at$|_time$|timestamp$|_on$|(^|_)(date|day|dob|birthday|born|expiry|expires|due|joined|signup)(_|$)", re.I)
PERSON = re.compile(r"(^|_)(first|last|full|middle|sur|given|family|display|customer|user|contact|owner|author)_?name$|^name$|^(surname|customer|author|owner|contact|person)$|^(first|last)$", re.I)
FIRST = "Asha John Maria Wei Fatima Carlos Priya Emma Kofi Olga Hiro Sara Daniel Amina Luca Nora Ravi".split()
LAST = "Rao Smith Garcia Chen Khan Silva Patel Brown Mensah Ivanova Tanaka Cohen Murphy".split()
FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y", "%d.%m.%Y", "%Y%m%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y")


@functools.lru_cache(maxsize=20000)
def dates(text):
    """Every way to read this text as a date: {format: date}."""
    text = re.sub(r"^(\S{8,10})[T ]\d\d:\d\d.*$", r"\1", text.strip())
    out = {}
    if not 8 <= len(text) <= 18 or not re.search(r"\d", text):
        return out
    for form in FORMATS:
        try:
            out[form] = datetime.strptime(text, form).date()
        except ValueError:
            pass
    return out


def mostly(values, test):
    values = [v for v in values if v not in (None, "")]
    return bool(values) and sum(1 for v in values if test(str(v))) * 2 > len(values)


def kind_of(col, table, engine):
    t, n = col.type.lower(), col.name.lower()
    if col.labels:
        return "enum"
    if t.endswith("[]"):
        return "array"
    for pat, k in ((r"bool", "bool"), (r"int(?!erval)|serial", "int"), (r"numeric|decimal|real|double|float|money", "num"), (r"timestamp|datetime", "stamp"), (r"^date", "date"),
                   (r"^time", "time"), (r"json", "json"), (r"uuid", "uuid"), (r"bytea|blob|binary", "bytes"), (r"interval", "interval"), (r"inet|cidr", "inet"), (r"char|text|clob|string|^name$|^$", "text")):
        if re.search(pat, t):
            break
    else:
        k = "other" if engine == "postgres" else "text"
    if k == "int" and re.search(r"^(is|has|can|should)_|_flag$|^(active|enabled|deleted|archived|verified|done|completed)$", n):
        return "flag"
    if k == "int" and re.search(r"_at$|timestamp", n):
        return "epoch"
    if k == "text":
        if any(re.search(r"json_valid|json_type", c, re.I) and n in words(c) for c in table.checks) or (engine == "sqlite" and re.search(r"json$|^meta(data)?$", n)):
            return "json"
        if re.search(r"uuid$|^guid$", n):
            return "uuid"
        if col.looks == "date" or DATEISH.search(n):
            return "stamp" if re.search(r"_at$|_time$|timestamp$", n) else "date"
    return k


def size_of(col):
    m = re.search(r"\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)", col.type)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (None, None)


def letters(i, n):
    s = ""
    while len(s) < n:
        s = chr(97 + i % 26) + s
        i //= 26
    return s


def parent(schema, refs, table, name):
    """The (table, column) that a column without a foreign key seems to point at."""
    ref, col = refs.get((table.name, name), (None, None))
    if ref in schema.tables:
        t = schema.tables[ref]
        col = col or (t.pk[0] if len(t.pk) == 1 else None)
        if col in t.cols:
            return ref, col
    if name.endswith("_id") and name not in table.pk:
        b = name[:-3]
        for guess in (b, b + "s", b + "es", b[:-1] + "ies"):
            t = schema.tables.get(guess)
            if t and len(t.pk) == 1:
                return guess, t.pk[0]


def future_links(schema, stmts):
    """Foreign keys that the SQL declares, so columns can be linked before the key exists."""
    refs = {}
    for s in stmts:
        for t in schema.tables.values():
            if not re.search(rf"\b{re.escape(t.name.split('.')[-1])}(_?new|_?tmp|_?temp)?\b", s.mask, re.I):
                continue
            for m in re.finditer(rf"foreign\s+key\s*\(\s*({NAME})\s*\)\s*references\s+({NAME})\s*(?:\(\s*({NAME})\s*\))?", s.mask, re.I):
                refs.setdefault((t.name, bare(m.group(1))), (bare(m.group(2)), bare(m.group(3) or "") or None))
            for m in re.finditer(rf"[(,]\s*({NAME})\s+[^,()]*?\breferences\s+({NAME})\s*(?:\(\s*({NAME})\s*\))?", s.mask, re.I):
                if not re.search(r"foreign\s+key", m.group(0), re.I):
                    refs.setdefault((t.name, bare(m.group(1))), (bare(m.group(2)), bare(m.group(3) or "") or None))
    return refs


MONEY = re.compile(r"amount|price|cost|fee|salary|balance|total|money|revenue|charge|discount|tax(?!i|o)", re.I)


class Maker:
    """Builds rows: ordinary ones, then one row per awkward value so a CHECK only costs that row."""

    def __init__(self, engine, schema, db, handle, assumed, seed, texts, rows, refs):
        self.refs = refs
        self.engine, self.schema, self.db, self.handle, self.assumed, self.rows = engine, schema, db, handle, assumed, rows
        self.rng, self.texts, self.pools, self.empty = random.Random(seed), texts, {}, {}

    def has(self, table, col, what):
        return (table.name, (col,), what) in self.assumed

    def hints(self, table, col):
        """Literals that the SQL compares this column with. Returns (values, True when a CHECK lists them)."""
        n, strict = re.escape(col.name), []
        for c in table.checks:
            if words(re.sub(r"'(?:[^']|'')*'", "", c)) & set(table.cols) == {col.name.lower()}:
                strict += [x.replace("''", "'") for x in re.findall(r"'((?:[^']|'')*)'", re.sub(r"::\s*\w+", "", c)) if not re.search(r"[%$^\\]", x)]
        if strict:
            return strict, True
        loose = []
        for text in self.texts:
            for m in re.finditer(rf"\b{n}\b[\"`\]]?\s*(?:=|<>|!=)\s*'((?:[^']|'')*)'|\b{n}\b[\"`\]]?\s+(?:not\s+)?in\s*\(([^()]*)\)|\bcase\s+{n}\b(.*?)\bend\b", text, re.I | re.S):
                got = [m.group(1)] if m.group(1) is not None else re.findall(r"'((?:[^']|'')*)'", m.group(2) or "") + re.findall(r"\bwhen\s+'([^']*)'", m.group(3) or "", re.I)
                loose += [x.replace("''", "'") for x in got]
        d = re.match(r"'([^']*)'", col.default or "")
        if d and loose:
            loose.append(d.group(1))
        return sorted(set(loose)), False

    def plain(self, table, col, i):
        k, r, (n, scale) = kind_of(col, table, self.engine), self.rng, size_of(col)
        name = col.name.lower()
        alone = table.pk == [name] or any(x["unique"] and x["cols"][-1:] == [name] for x in table.indexes) or any(cs[-1:] == (name,) and w == "unique" and t == table.name for t, cs, w in self.assumed)
        if k == "enum":
            return r.choice(col.labels)
        if k == "bool":
            return r.random() < 0.5
        if k == "flag":
            return int(r.random() < 0.5)
        if k == "epoch":
            return 1700000000 + i
        if k == "int":
            return i if alone else r.randint(1, 100)
        if k == "num":
            top = 10 ** min(3, (n - scale) if n else 3) - 1
            return Decimal(i if alone else r.randint(1, max(1, top))) + (Decimal(r.randint(0, 99)) / 100 if not n or scale >= 2 else 0)
        if k in ("stamp", "date", "time"):
            s = datetime(2024, 1 + i % 12, 1 + i % 28, i % 24, i % 60, i // 60 % 60).isoformat(" ")
            return {"stamp": s, "date": s[:10], "time": s[11:]}[k]
        if k == "json":
            return json.dumps({"n": i})
        if k == "uuid":
            return str(uuid.UUID(int=r.getrandbits(128), version=4))
        if k == "bytes":
            return bytes([i % 256, i // 256 % 256, 255])
        if k in ("array", "interval", "inet", "other"):
            return {"array": "{}", "interval": f"{i} minutes", "inet": f"10.0.{i // 250 % 250}.{i % 250}"}.get(k)
        vals, strict = self.hints(table, col)
        if vals and not alone and (strict or self.has(table, name, "plain") or r.random() < 0.7):
            return r.choice(vals)
        if col.looks == "number" or self.numeric(name):
            whole = i if alone else r.randint(1, 100)
            return f"{whole}.{r.randint(1, 99):02d}" if MONEY.search(name) and i % 2 and (not n or n > 9) else str(whole)
        if PERSON.search(name) or col.looks == "name":
            a, b = FIRST[i % len(FIRST)], LAST[i % len(LAST)] + (f" {i}" if i > len(FIRST) * len(LAST) else "")
            s = a if re.search("first|given", name) and not alone else b if re.search("last|surname|family", name) and not alone else f"{a} {b}"
            return s if not n or len(s) <= n else letters(i, n)
        s = f"user{i}@example.com" if "email" in name else f"https://example.com/{i}" if re.search(r"url|link|website", name) else f"+1 555 {i:07d}" if "phone" in name else f"{name} {i}"
        return s if not n or len(s) <= n else letters(i, n)

    def numeric(self, name):
        """True for a text column that is named like a number, or that the SQL treats as one."""
        kind = r"(?:int|bigint|smallint|numeric|decimal|real|double|float)"
        n = rf"\b{re.escape(name)}\b[\"`\]]?"
        return bool(MONEY.search(name) or re.search(r"^(age|year|count|score|rank)$|qty|quantity|_count$", name)
                    or any(re.search(rf"{n}\s*(?:::\s*|\s(?:as\s+|(?:set\s+data\s+)?type\s+)?){kind}|{n}\s*[*/]|[*/]\s*{n}", t, re.I) for t in self.texts))

    def edges(self, table, col):
        name, k, (n, scale) = col.name.lower(), kind_of(col, table, self.engine), size_of(col)
        out = [] if col.notnull or self.has(table, name, "notnull") else [None, None, None]
        if self.has(table, name, "plain"):
            return out
        t = col.type.lower()
        if k == "int":
            big = 32767 if re.search(r"smallint|int2", t) else 2147483647 if self.engine == "postgres" and not re.search(r"big|int8", t) else 9007199254740993
            out += [0, -1, big]
        elif k == "num":
            exact = [Decimal(10) ** (n - scale) - Decimal(1).scaleb(-scale)] if n and n > scale else [Decimal("1234567.891"), Decimal("0.1"), Decimal("1e-7")]
            exact += [x for x in (Decimal("499"), Decimal("499.50"), Decimal("0.29"), Decimal("19.99")) if not n or (scale >= 2 or x == x.to_integral_value()) and x < Decimal(10) ** (n - scale)]
            out += [0, Decimal("-1.25") if not n or scale >= 2 else -1] + exact
        elif k == "stamp":
            out += ["1999-12-31 23:59:59.123456", "2024-02-29 00:00:00", "2024-02-29 13:45:10", "2024-02-29 13:45:59"]
        elif k == "date":
            out += ["1999-12-31", "2024-02-29"]
        elif k == "json":
            out += ["{}", '{"a": [1, null, "\\u00e9"]}']
        elif k == "array":
            out += ["{NULL}"]
        if k in ("stamp", "date") and re.search(r"char|text|clob|string|^$", t) and not re.search(r"current_|now|strftime|date", col.default or "", re.I):
            odd = ["2024-07-01", "01/07/2024", "07/25/2024", "25-12-2023", "2024/07/01", "20240701", "1 Jul 2024", "Jul 1, 2024", "2024-07-01T09:30:00Z", ""]
            out += [x for x in odd if not n or len(x) <= n]
        elif k == "text":
            odd = ["", "Zo\u00eb \u6771\u4eac \U0001f389", "O'Brien \"Bob\"", " padded ", "0012", LONG if not n else (LONG * (n // len(LONG) + 1))[:n - 1] + "z"]
            sample = str(self.plain(table, Col(col.name, "text"), 1))
            odd += [LONG + "tail", "padded", sample, sample.upper(), sample.title()]
            if PERSON.search(name) or col.looks == "name":
                odd += ["Cher", "Mary Ann van der Berg", "Rao, Asha"]
            if col.looks == "number" or self.numeric(name):
                odd += ["499", "499.50", "0.29", "1,200", "\u20b91,200.50", "-5.25", "12,500", "1,234.56", "1e3", " 42 "]
            if "email" in name:
                odd += ["User1@Example.com", "USER2@EXAMPLE.COM"]
            out += [x for x in odd if not n or len(x) <= n]
        return out


    def links(self, table):
        hard = [(tuple(f["cols"]), f["ref"], tuple(f["refcols"]), False) for f in table.fks if f["ref"] in self.schema.tables]
        used = {c for cs, *_ in hard for c in cs}
        soft = [((c,), p[0], (p[1],), True) for c in table.cols if c not in used for p in [parent(self.schema, self.refs, table, c)] if p]
        return hard + soft

    def order(self):
        left, out = dict(self.schema.tables), []
        for strict in (True, False):
            moved = True
            while moved:
                moved = False
                for n, t in list(left.items()):
                    if not any(ref in left and ref != n for _, ref, _, soft in self.links(t) if strict or not soft):
                        out.append(left.pop(n))
                        moved = True
        return out + list(left.values())

    def fill(self, skip=()):
        for table in self.order():
            if table.name in skip:
                continue
            error = self.fill_table(table)
            if not self.db.values(self.handle, table, [next(iter(table.cols.values())).name] if table.cols else []):
                self.empty[table.name] = error or "no rows were accepted"

    def pool(self, ref, cols):
        t = self.schema.tables[ref]
        got = self.db.values(self.handle, t, [t.cols[c].name for c in cols])
        return [v for v in got if None not in v]

    def fill_table(self, table):
        cols = [c for c in table.cols.values() if not c.generated and not c.auto]
        links = self.links(table)
        uniq = [cs for t, cs, w in self.assumed if w == "unique" and t == table.name]
        seen, made, error = {u: set() for u in uniq}, [], None

        def base(i, own):
            row = {c.name.lower(): self.plain(table, c, i) for c in cols}
            for cs, ref, refcols, _ in links:
                pool = own if ref == table.name else self.pools.get((ref, refcols), [])
                pick = self.rng.choice(pool) if pool else (None,) * len(cs)
                row.update(zip(cs, pick))
            return row

        def keep(rows):
            for row in rows:
                keys = {u: tuple(v.strip().casefold() if isinstance(v, str) else v for v in (row.get(c) for c in u)) for u in uniq}
                if all(None in k or k not in seen[u] for u, k in keys.items()):
                    for u, k in keys.items():
                        seen[u].add(k)
                    yield row

        def send(rows):
            nonlocal error
            rows = list(keep(rows))
            made.extend(rows)
            if not cols:
                sql = [f"INSERT INTO {table.sql_name} DEFAULT VALUES"] * len(rows)
            else:
                sql = [f"INSERT INTO {table.sql_name} ({', '.join(qi(c.name) for c in cols)}) VALUES ({', '.join(self.db.literal(r[c.name.lower()]) for c in cols)})" for r in rows]
            if sql:
                error = self.db.insert(self.handle, sql) or error

        def obey():
            for t, rule, what in sorted(self.assumed):
                if what == "check" and t == table.name:
                    self.db.insert(self.handle, [f"DELETE FROM {table.sql_name} WHERE NOT ({rule[0]})"])

        for _, ref, refcols, _ in links:
            if ref != table.name and (ref, refcols) not in self.pools:
                self.pools[ref, refcols] = self.pool(ref, refcols)
        have = self.db.values(self.handle, table, [c.name for c in table.cols.values()]) if table.cols else []
        for row in have:
            row = dict(zip(table.cols, row))
            for u in uniq:
                seen[u].add(tuple(v.strip().casefold() if isinstance(v, str) else v for v in (row[c] for c in u)))
        first = 1000 if have else 0  # stay clear of ids and names in the seed file
        send(base(i, []) for i in range(first + 1, first + self.rows + 1))
        obey()  # before any row points at a row that breaks an assumed CHECK
        own = next((self.pool(table.name, rc) for _, ref, rc, _ in links if ref == table.name), [])
        i, extra = first + self.rows, []
        linked = {c for cs, *_ in links for c in cs}
        fixed = set(table.pk) | {c for x in table.indexes if x["unique"] for c in x["cols"]}
        for c in cols:
            n = c.name.lower()
            soft = any(cs == (n,) and s for cs, _, _, s in links)
            odd = self.edges(table, c) if n not in linked else ([None, None] if not c.notnull and not self.has(table, n, "notnull") else [])
            if soft and not self.has(table, n, "linked"):
                odd.append(MISSING.get(kind_of(c, table, self.engine), "missing-id"))
            for v in odd:
                i += 1
                extra.append({**base(i, own), n: v})
        for twin in self.rng.sample(made, min(5, len(made))):
            i += 1
            fresh = base(i, own)
            extra.append({k: fresh[k] if k in fixed else v for k, v in twin.items()})
        send(extra)
        obey()
        return error


# ---------- comparing ----------

class Finding:
    def __init__(self, level, subject, text, data=False):
        self.level, self.subject, self.text, self.data = level, subject, text, data
        self.from_text = self.fill = self.lost = self.parent = None
        self.rank, self.queries = 5, []


def number(v):
    if isinstance(v, bool) or v is None or isinstance(v, bytes):
        return None
    try:
        d = Decimal(str(v).strip())
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def moment(v):
    s = str(v).strip().replace("T", " ").replace("Z", "+00")
    m = re.match(r"(\d{4,}-\d\d-\d\d)(?: (\d\d:\d\d(?::\d\d)?)(\.\d+)?)?([+-]00(?::?00)?)?$", s)
    return (m.group(1), ((m.group(2) or "00:00") + ":00")[:8], (m.group(3) or "").rstrip("0.")) if m else None


def same(a, b, ta="", tb=""):
    if a == b or (a is not None and b is not None and str(a) == str(b)):
        return True
    if a is None or b is None:
        return False
    flags = {"t": 1, "f": 0, "true": 1, "false": 0}
    if "bool" in (ta + tb).lower():
        a, b = (flags.get(str(x).lower(), x) for x in (a, b))
    texty = lambda t, v: isinstance(v, str) and (not t or re.search(r"char|text|clob", t, re.I))
    x, y = number(a), number(b)
    if x is not None and y is not None and x == y and not (texty(ta, a) and texty(tb, b)):
        return not any(re.match(r"\s*[-+]?0\d", str(v)) for v in (a, b))
    x = moment(a)
    if x and x == moment(b):
        return True
    if isinstance(a, str) and isinstance(b, str):
        if a.lstrip()[:1] in "{[" and a.strip():
            try:
                return json.loads(a) == json.loads(b)
            except ValueError:
                return False
        if re.match(r"char(acter)?\s*\(", ta + "|" + tb, re.I) or re.search(r"\|char(acter)?\s*\(", ta + "|" + tb, re.I):
            return a.rstrip() == b.rstrip()
    return False


def keyed(v):
    n = number(v)
    if n is not None and not re.match(r"\s*[-+]?0\d", str(v)):
        return format(n.normalize(), "f")
    return str(v)


def show(v):
    if v is None:
        return "NULL"
    s = v if isinstance(v, str) else str(v)
    s = s if len(s) <= 40 else f"{s[:28]}... ({len(s)} chars)"
    return repr(s) if isinstance(v, str) else s


class Sql:
    """What the new migration says it does on purpose."""

    def __init__(self, stmts, known=True):
        self.known, self.stmts = known, stmts
        self.updates, self.deletes, self.inserts, self.fresh, self.gone, self.renames = [], set(), set(), set(), set(), {}
        for s in stmts:
            m = s.mask
            body = re.sub(r"^create\s+.*?\btrigger\b.*$", "", m, flags=re.I)
            for x in re.finditer(rf"\bupdate\s+(?:only\s+)?({NAME})\s+(?:as\s+)?(?:\w+\s+)?set\s+(.*)", body, re.I):
                self.updates.append((bare(x.group(1)), x.group(2)))
            for pat, into in ((rf"^(?:with\b.*\)\s*)?delete\s+from\s+(?:only\s+)?({NAME})", self.deletes), (rf"^truncate\s+(?:table\s+)?(?:only\s+)?({NAME})", self.deletes),
                              (rf"\binsert\s+(?:or\s+\w+\s+)?into\s+({NAME})", self.inserts), (rf"^create\s+(?:temp\w*\s+|unlogged\s+)*table\s+(?:if\s+not\s+exists\s+)?({NAME})", self.fresh)):
                into.update(bare(x.group(1)) for x in re.finditer(pat, body, re.I))
            for x in re.finditer(rf"\bdrop\s+(index|constraint|trigger|view|materialized\s+view)\s+(?:concurrently\s+)?(?:if\s+exists\s+)?({NAME})", m, re.I):
                self.gone.add(bare(x.group(2)).split(".")[-1])
            t = re.match(rf"alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?({NAME})\s+(.*)", m, re.I)
            if t:
                table = bare(t.group(1))
                for x in re.finditer(rf"\balter\s+(?:column\s+)?({NAME})\s+drop\s+(default|not\s+null)", t.group(2), re.I):
                    self.gone.add(f"{table}.{bare(x.group(1))} {'default' if x.group(2).lower() == 'default' else 'notnull'}")
                x = re.match(rf"rename\s+to\s+({NAME})", t.group(2), re.I)
                if x:
                    self.renames[table] = bare(x.group(1))
                else:
                    x = re.match(rf"rename\s+(?:column\s+)?({NAME})\s+to\s+({NAME})", t.group(2), re.I)
                    if x and not re.match(r"rename\s+constraint\b", t.group(2), re.I):
                        self.renames[table, bare(x.group(1))] = bare(x.group(2))

    def updated(self, table, cols):
        return any((t == table or t in table or table in t) and any(re.search(rf"\b{re.escape(c)}\b[\"`\]]?\s*[=,)]", body, re.I) for c in cols) for t, body in self.updates)


def mark_seed(tables, planted, empty):
    """Remember which rows came from the seed file."""
    for n, t in tables.items():
        if n in planted.tables:
            key = lambda row: tuple(keyed(row[c]) for c in (t.pk or t.cols))
            keys = {key(x) for x in planted.tables[n].rows} - {key(x) for x in empty.tables[n].rows}
            t.mine = {id(x) for x in t.rows if key(x) in keys}


def row_text(t, row):
    cols = list(t.pk) + [c for c in t.cols if c not in t.pk and row[c] is not None]
    return ", ".join(f"{c}={show(row[c])}" for c in cols[:5])


def name_rows(t, rows, limit=5):
    return "".join(f"\n  {row_text(t, x)}" for x in rows[:limit]) + (f"\n  and {len(rows) - limit} more" if len(rows) > limit else "")


def pair_rows(a, b, colmap):
    """Match old rows with new rows on the primary key. None when that cannot work."""
    if not a.pk or any(c not in colmap for c in a.pk):
        return None
    key = lambda r, cols: tuple(keyed(r[c]) for c in cols)
    new = {key(r, [colmap[c] for c in a.pk]): r for r in b.rows}
    if len(new) != len(b.rows):
        return None
    pairs = [(r, new.get(key(r, a.pk))) for r in a.rows]
    if a.rows and b.rows and sum(1 for _, x in pairs if x) * 2 < min(len(a.rows), len(b.rows)):
        return None
    return pairs


def column_equal(pairs, a, b, x, y):
    return all(n is not None and same(o[x], n[y], a.cols[x].type, b.cols[y].type) for o, n in pairs if n is not None)


def holds(rows, col):
    return {keyed(r[col]) for r in rows if r[col] is not None}


def find_moved(before, after, table, col):
    vals = holds(before.tables[table].rows, col)
    if len(vals) < 5:
        return None
    for n, t in after.tables.items():
        for c in t.cols:
            old = before.tables.get(n)
            if not (old and c in old.cols) and vals <= holds(t.rows, c):
                return f"{n}.{c}"


def map_tables(before, after, sql):
    m = {n: n for n in before.tables if n in after.tables}
    spare = [n for n in after.tables if n not in before.tables]
    for n, t in before.tables.items():
        if n in m:
            continue
        guess = sql.renames.get(n)
        if guess not in spare:
            guess = next((s for s in spare if len(set(t.cols) & set(after.tables[s].cols)) * 5 >= len(t.cols) * 3 and len(after.tables[s].rows) == len(t.rows)
                          and all(holds(t.rows, c) == holds(after.tables[s].rows, c) for c in t.pk if c in after.tables[s].cols)), None)
        if guess:
            m[n] = guess
            spare.remove(guess)
    return m


def map_columns(a, b, sql):
    m = {c: c for c in a.cols if c in b.cols}
    spare = [c for c in b.cols if c not in a.cols]
    for c in a.cols:
        said = sql.renames.get((a.name, c))
        if c not in m and said in spare:
            m[c] = said
            spare.remove(said)
    lost = [c for c in a.cols if c not in m]
    if lost and spare and a.pk and all(c in m for c in a.pk):
        pairs = pair_rows(a, b, m)
        for c in lost:
            if pairs and len(holds(a.rows, c)) > 1:
                hit = next((s for s in spare if column_equal(pairs, a, b, c, s)), None)
                if hit:
                    m[c] = hit
                    spare.remove(hit)
    return m


def compare(before, after, sql, down=False):
    out, gone_names = [], []
    add = lambda *a, **k: out.append(Finding(*a, **k))
    tables = map_tables(before, after, sql)
    for n, a in before.tables.items():
        if n not in tables:
            moved = [find_moved(before, after, n, c) for c in a.cols if len(holds(a.rows, c)) >= 5]
            if moved and all(moved):
                add("CHECK", n, f"Table is gone. Its data now looks to be in {', '.join(sorted(set(moved)))}.", data=True)
            else:
                add("PROBLEM", n, f"Table is gone, with {len(a.rows)} rows. Only a backup can bring them back.", data=True)
            gone_names.append((n, None))
            continue
        b = after.tables[tables[n]]
        if b.name != n:
            add("CHECK", n, f"Table renamed to {b.name}. Its data was kept.")
            gone_names.append((n, None))
        cols = map_columns(a, b, sql)
        for c in a.cols:
            subject = f"{n}.{c}"
            if c not in cols:
                full, moved = sum(1 for r in a.rows if r[c] is not None), find_moved(before, after, n, c)
                if moved:
                    add("CHECK", subject, f"Column is gone. Its data now looks to be in {moved}.", data=True)
                elif a.cols[c].generated:
                    add("CHECK", subject, "Computed column is gone.")
                else:
                    add("PROBLEM", subject, f"Column is gone. {full} of {len(a.rows)} test rows had a value in it. Only a backup can bring them back.", data=True)
                gone_names.append((n, c))
            elif cols[c] != c:
                add("CHECK", subject, f"Column renamed to {cols[c]}. Its data was kept.")
                gone_names.append((n, c))
        out += compare_rows(a, b, cols, sql, down)
        out += compare_rules(a, b, cols, tables, sql, down)
        if down:
            for c in b.cols:
                if c not in cols.values():
                    add("PROBLEM", f"{n}.{c}", "The down step leaves this column behind.")
        elif a.oid and a.oid == b.oid and a.node != b.node and n not in sql.deletes:
            add("CHECK", n, "PostgreSQL rewrote this whole table. On a big table, every read and write waits until that ends.")
    for v in before.views:
        if v not in after.views:
            add("CHECK" if v.lower() in sql.gone else "PROBLEM", v, "View is gone.")
    for what, err in after.broken.items():
        if what not in before.broken and what.split()[-1].lower() not in {n for n, _ in gone_names}:
            add("PROBLEM", what, f"No longer works: {err}")
    if down:
        for v in after.views:
            if v not in before.views:
                add("PROBLEM", v, "The down step leaves this view behind.")
        for n in after.tables:
            if n not in before.tables and n not in tables.values():
                add("PROBLEM", n, "The down step leaves this table behind.")
    return out, gone_names, tables


def compare_rows(a, b, cols, sql, down=False):
    out, n = [], a.name
    if not (a.readable and b.readable):
        return [Finding("CHECK", n, "Too many columns to compare its data.")]
    pairs = pair_rows(a, b, cols)
    lost = sum(1 for _, x in pairs if x is None) if pairs is not None else max(0, len(a.rows) - len(b.rows))
    meant = sql.known and not down and any(t == n or t == b.name for t in sql.deletes)
    if lost:
        f = Finding("PROBLEM", n, f"{lost} of {len(a.rows)} rows are gone" + (", deleted by the migration." if meant else ", and no DELETE in the migration names this table." if sql.known and not down else "."), data=True)
        f.rank, f.lost = 0, [o for o, x in pairs if x is None] if pairs is not None else []
        seedy = [o for o in f.lost if id(o) in a.mine]
        if seedy:
            f.text += f"\nFrom your seed file, {plural(len(seedy), 'row')} of {len(a.mine)}:" + name_rows(a, seedy)
        elif f.lost:
            f.text += (" None came from your seed file." if a.mine else "") + "\nFor example:" + name_rows(a, f.lost, 3)
        out.append(f)
    extra = len(b.rows) - (len(a.rows) - lost)
    if extra > 0 and not (sql.known and b.name in sql.inserts):
        out.append(Finding("CHECK", n, f"{extra} rows appeared that were not there before.", data=True))
    elif extra > 0:
        out.append(Finding("NOTE", n, f"The migration adds {extra} rows.", data=True))
    for x, y in cols.items():
        ca, cb, subject = a.cols[x], b.cols[y], f"{n}.{x}"
        if ca.generated or cb.generated or (pairs is None and [x] == a.pk):
            continue
        if pairs is None:
            left = Counter(keyed(r[x]) for r in a.rows)
            left.subtract(Counter(keyed(r[y]) for r in b.rows))
            bad = [k for k, v in left.items() if v > 0 for _ in range(v)]
            if len(bad) > lost:
                out.append(Finding("CHECK" if sql.updated(n, [x, y]) else "PROBLEM", subject, f"About {len(bad)} values are different or gone, for example {show(bad[0])}.", data=True))
            continue
        diff = [(o[x], w[y]) for o, w in pairs if w is not None and not same(o[x], w[y], ca.type, cb.type)]
        filled, diff = [d for d in diff if d[0] is None], [d for d in diff if d[0] is not None]
        if filled:
            out.append(Finding("NOTE", subject, f"{len(filled)} NULLs became {', '.join(sorted({show(v) for _, v in filled})[:3])}.", data=True))
        if not diff:
            continue
        cut = [d for d in diff if d[1] is None or (str(d[1]) != "" and str(d[0]).startswith(str(d[1])))]
        retyped = squash(ca.type) != squash(cb.type)
        other = next((z for z in a.cols if z != x and len(holds(a.rows, z)) > 1 and all(w is None or same(o[z], w[y]) for o, w in pairs)), None)
        first = {keyed(o[x]) for o, _ in pairs if id(o) in a.mine}
        eg = "; ".join(f"{show(o)} became {show(w)}" for o, w in sorted(cut or diff, key=lambda d: (keyed(d[0]) not in first, len(str(d[0]))))[:3])
        why = f" The type went from {ca.type or 'none'} to {cb.type or 'none'}." if retyped else f" It now holds what was in {other}." if other else ""
        meant = sql.updated(n, [x, y]) if sql.known else not (cut or retyped or other)
        if meant and not other and not down:
            out.append(judge(subject, f"The migration rewrites {x}", [(o[x], w[y], id(o) in a.mine) for o, w in pairs if w is not None], ca.type, cb.type, x, y))
            continue
        out.append(Finding("CHECK" if meant and not other else "PROBLEM", subject, f"{len(diff)} of {len(a.rows)} values changed: {eg}.{why}", data=True))
        if retyped and re.search(r"char|text|clob|string|^$", ca.type, re.I):
            out[-1].from_text = (n, x)
    return out


# ---------- values worked out from other values ----------

RISKY = re.compile(r"\bcast\s*\(|::\s*(?!text|varchar|citext)\w|\b(round|trunc|floor|ceil(ing)?|substr(ing)?|left|right|replace|split_part|instr|strftime|to_(date|timestamp|number|char)|date|extract|lower|upper|printf)\s*\(|[\w)\"]\s*[*/%]\s*[\w(\"]|[\w)\"]\s+[-+]\s+[\w(\"]", re.I)


def pieces(text, seps=","):
    """Split on a separator outside quotes and brackets. `seps` may be a comma or a regex of keywords."""
    out, depth, at, i = [], 0, 0, 0
    word = None if seps == "," else re.compile(rf"\b(?:{seps})\b", re.I)
    while i < len(text):
        c = text[i]
        if c in "'\"`":
            j = text.find(c, i + 1)
            i = len(text) if j < 0 else j + 1
            continue
        depth += {"(": 1, ")": -1}.get(c, 0)
        if not depth and (c == "," if word is None else word.match(text, i) and not re.match(r"\w", text[i - 1:i] or " ")):
            out.append(text[at:i])
            if word:
                return out + [text[i:]]
            at = i + 1
        i += 1
    return out + [text[at:]]


class Fill:
    def __init__(self, stmt, table, col, expr, source, select=None):
        self.stmt, self.table, self.col, self.expr, self.source, self.select = stmt, table, col, " ".join(expr.split()), source, select or {}
        self.names = words(re.sub(r"'(?:[^']|'')*'", " ", self.expr))
        self.risky = bool(RISKY.search(re.sub(r"'(?:[^']|'')*'", "''", self.expr)))
        self.bare = bool(re.fullmatch(NAME, self.expr))


def trace_fills(stmts, sql):
    """Which column is filled with which expression, read from UPDATE, INSERT ... SELECT, USING and GENERATED."""
    out = []
    todo = list(stmts)
    for s in stmts:  # look inside DO blocks too
        m = re.match(r"do\b[^$]*\$(\w*)\$(.*)\$\1\$", s.clean, re.I | re.S)
        if m:
            for x in split(re.sub(r"\b(begin|then|loop|else)\b", ";", m.group(2), flags=re.I), s.file, s.line):
                todo.append(x)
    for s in todo:
        c = s.clean.strip().rstrip(";")
        m = re.match(rf"update\s+(?:only\s+)?({NAME})\s+(?:(?:as\s+)?(?!set\b)\w+\s+)?set\s+(.*)", c, re.I | re.S)
        if m:
            table = bare(m.group(1))
            for part in pieces(pieces(m.group(2), "where|from|returning")[0]):
                x = re.match(rf"\s*({NAME})\s*=\s*(.*)", part, re.S)
                if x:
                    out.append(Fill(s, table, bare(x.group(1)).split(".")[-1], x.group(2), table))
        m = re.match(rf"insert\s+(?:or\s+\w+\s+)?into\s+({NAME})\s*(\([^()]*\))?\s*(?:overriding\s+\w+\s+value\s+)?select\s+(?:distinct\s+)?(.*)", c, re.I | re.S)
        if m:
            got = pieces(m.group(3), "from")
            src = re.match(rf"from\s+(?:only\s+)?({NAME})", got[1], re.I) if len(got) > 1 else None
            exprs = [re.sub(rf"\s+as\s+{NAME}\s*$", "", x.strip(), flags=re.I) for x in pieces(got[0])]
            cols = [bare(x) for x in m.group(2).strip("()").split(",")] if m.group(2) else list(range(len(exprs)))
            select = dict(zip(cols, exprs))
            if src and len(cols) == len(exprs):
                out += [Fill(s, bare(m.group(1)), col, e, bare(src.group(1)), select) for col, e in select.items()]
        m = re.match(rf"alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?({NAME})\s+(.*)", c, re.I | re.S)
        if m:
            table = bare(m.group(1))
            for part in pieces(m.group(2)):
                x = re.match(rf"\s*alter\s+(?:column\s+)?({NAME})\s.*?\busing\s+(.*)", part, re.I | re.S)
                g = re.match(rf"\s*add\s+(?:column\s+)?(?:if\s+not\s+exists\s+)?({NAME})\s.*?\bas\s*(\()", part, re.I | re.S)
                if x:
                    out.append(Fill(s, table, bare(x.group(1)), x.group(2), table))
                elif g and not re.search(r"\bas\s+identity\b", part, re.I):
                    out.append(Fill(s, table, bare(g.group(1)), balanced(part, g.start(2)), table))
    for f in out:
        f.table = sql.renames.get(f.table, f.table)
    return out


def shown(o):
    return ", ".join(map(show, o)) if isinstance(o, tuple) else show(o)


def beside(x, y, rows):
    left, right = [shown(o) for o, _, _ in rows], [show(w) for _, w, _ in rows]
    wide, far = max([len(x) + 4] + [len(v) for v in left]), max([len(y) + 4] + [len(v) for v in right])
    return "\n" + f"{'old ' + x:<{wide}}  new {y}" + "".join(f"\n{v:<{wide}}  " + (f"{w:<{far}}  seed" if m else w) for v, w, (_, _, m) in zip(left, right, rows))


def judge(subject, lead, rows, tx, ty, x, y, expr=None, kept=False):
    """Compare old and new values. If the old column goes away, ask whether anything was lost.
    If it stays, ask only whether the new values look wrong. Rows are (old, new, came from the seed)."""
    key = lambda o: tuple(map(keyed, o)) if isinstance(o, tuple) else keyed(o)
    blank = lambda o: all(blank(v) for v in o) if isinstance(o, tuple) else o is None or str(o).strip() == ""
    unique = {}
    for o, w, mine in rows:
        if o is None or isinstance(o, tuple) and all(v is None for v in o):
            continue
        at = (key(o), keyed(w))
        if at not in unique or mine and not unique[at][2]:
            unique[at] = (o, w, mine)
    has = sorted(unique.values(), key=lambda d: not d[2])
    bad, flagged, why = [], [], []
    wrong = lossy = False

    def blame(hit, text):
        hit = sorted(hit, key=lambda d: not d[2])
        flagged.extend(hit)
        bad.extend(d for d in hit[:3] if d not in bad)
        why.append(text)

    def first(hit, *best):
        return sorted(hit, key=lambda d: (not d[2], str(d[0]) not in best, len(str(d[0])) < 3, len(str(d[0]))))[0]

    single = [(d, number(d[0]), number(d[1])) for d in has if not isinstance(d[0], tuple)]
    olds = [d for d, _, _ in single if dates(str(d[0]))]
    dated = len(olds) * 2 > sum(1 for d, _, _ in single if not blank(d[0])) and (DATEISH.search(x) or DATEISH.search(y) or any(dates(str(d[1])) for d in olds))
    if dated:
        part = lambda w: re.fullmatch(r"\d{4}(-\d\d)?|\d{1,2}", str(w).strip()) or (number(w) is not None and abs(number(w)) >= 100000000 and not dates(str(w)))
        broken = [d for d in olds if not blank(d[1]) and not dates(str(d[1])) and not part(d[1])]
        near = lambda d: any(abs(a - b) <= timedelta(days=1) for a in dates(str(d[0])).values() for b in dates(str(d[1])).values())
        moved = [d for d in olds if dates(str(d[1])) and not near(d)]
        for hit, text in ((broken, "real dates came out broken"), (moved, "dates became a different date")):
            if hit:
                eg = first(hit, "2024-07-01")
                blame([eg] + [d for d in hit if d != eg], f"{len(hit)} {text}, such as {show(eg[0])} which became {show(eg[1])}")
                wrong = wrong or any(d[2] or "%Y-%m-%d" in dates(str(d[0])) for d in hit)
        good = [d for d in has if not isinstance(d[0], tuple) and dates(str(d[1]))]
        forms = [set(dates(str(d[1]))) for d in good]
        if forms and not set.intersection(*forms):
            one = good[0]
            two = next((d for d, f in zip(good, forms) if not f & forms[0]), None) or good[forms.index(min(forms, key=len))]
            blame([one, two], f"the new values mix date formats, such as {show(one[1])} and {show(two[1])}")
    ratios = Counter((b / a).normalize().quantize(Decimal("1e-9")) for _, a, b in single if a and b and abs(b / a) < Decimal("1e15"))
    k, times = ratios.most_common(1)[0] if ratios and not dated else (None, 0)
    if times >= 3:
        off = [(d, b, a * k) for d, a, b in single if a is not None and b is not None and abs(b - a * k) > max(Decimal("1e-6"), abs(a * k) * Decimal("1e-9"))]
        cut = [(d, right) for d, b, right in off if abs(b - right) >= 1]
        if cut:
            wrong = True
            eg = first([d for d, _ in cut], "499.50", "499.5")
            right = next(q for d, q in cut if d == eg)
            blame([eg] + sorted((d for d, _ in cut if d != eg), key=lambda d: len(str(d[0]))),
                  f"{len(cut)} of {len(has)} values come out wrong: most are multiplied by {k.normalize():f}, but {show(eg[0])} became {show(eg[1])}, not {right.normalize():f}")
        elif off:
            lossy = True
            blame([d for d, _, _ in off], f"{len(off)} values are rounded")
        text = [d for d, a, b in single if a is None and b is not None]
        if text:
            lossy = True
            comma = sorted(text, key=lambda d: (not d[2], not re.match(r"\d+,", str(d[0])), not re.search(r"\d", str(d[0]))))
            blame(comma, f"text that is not a plain number was turned into one, such as {show(comma[0][0])}")
    none = [d for d in has if d[1] is None]
    if none:
        lossy = True
        blame(none, f"{len(none)} values became NULL")
    empty = [d for d in has if isinstance(d[1], str) and blank(d[1]) and not blank(d[0])]
    if empty:
        lossy = True
        blame(empty, f"{len(empty)} values became empty text, such as {shown(first(empty)[0])}")
    groups = {}
    for d in has:
        if d[1] is not None and not (kept and (isinstance(d[0], tuple) or number(d[0]) is None or number(d[1]) is None or dated)):
            groups.setdefault(keyed(d[1]), {})[key(d[0])] = d
    merged = [sorted(g.values(), key=lambda d: not d[2]) for g in groups.values() if len(g) > 1]
    if merged:
        lossy = True
        two = min(merged, key=lambda g: (not g[0][2], sum(len(str(d[0])) for d in g[:2]) + (len(str(g[0][1])) < 2) * 50))[:2]
        blame(two, f"different values become the same one, such as {shown(two[0][0])} and {shown(two[1][0])}")
    if len(has) < 2 and not kept:
        why.append("there were too few different values to tell")
    mine = [d for d in has if d[2]]
    sample = [d for d in bad if d[2]] + [d for d in mine if d in flagged and d not in bad] + [d for d in mine if d not in flagged]
    sample = sample[:8]
    fine = sorted((d for d in has if d not in flagged and not d[2]), key=lambda d: len(str(d[0])))
    sample += [d for d in bad if not d[2]][:max(3, 7 - len(sample))] + fine[len(fine) // 2:][:2]
    asked = f"\nSQL at {expr.stmt.where()}: {expr.expr[:160]}" + (f"   ({x} is {tx})" if tx else "") if expr else ""
    hurt = sum(1 for d in mine if d in flagged)
    if why:
        text = "; ".join(why)
        text = f"{lead}. {text[0].upper() + text[1:]}."
        if not kept and lossy:
            text += " The old column does not keep its values, so they cannot be worked back."
        f = Finding("PROBLEM" if wrong or hurt else "VALUE", subject, text + (f"\nYour own seed rows show it too: {hurt} of {len(mine)} values." if hurt else "") + asked + beside(x, y, sample), data=True)
        f.rank = 1 if wrong or hurt else 5
    else:
        text = "The old column stays, and the new values look sound on this data." if kept else "On this data every old value can be worked back."
        f = Finding("CHECK" if expr is None or expr.risky else "NOTE", subject, f"{lead}. {text}{asked}{beside(x, y, sample)}" if sample else f"{lead}. {text}{asked}", data=True)
    f.fill = expr
    return f


def linked_rows(a, b, select):
    """Pair rows of an old table with rows of a new one that keeps its key."""
    if len(a.pk) != 1:
        return None
    ids = {keyed(r[a.pk[0]]): r for r in a.rows}
    names = [c for c, e in select.items() if bare(e).split(".")[-1] == a.pk[0]] if select else [c for c in b.cols if c != "id" or len(b.cols) > 1]
    for c in names:
        vals = [keyed(r[c]) for r in b.rows if c in b.cols and r[c] is not None]
        if len(vals) > 2 and len(set(vals)) == len(vals) and set(vals) <= set(ids):
            return [(ids[keyed(r[c])], r) for r in b.rows if r[c] is not None]


def likely_source(pairs, a, y):
    """Without SQL to read: the old column whose values best explain the new ones."""
    best = (0, None)
    for c in a.cols:
        got = [(o[c], w[y]) for o, w in pairs if o[c] is not None and w[y] is not None]
        if len(got) < 3 or c in a.pk:
            continue
        lead = lambda v: number(v) if number(v) is not None else number((re.match(r"\s*-?\d+(\.\d+)?", str(v)) or [""])[0])
        ratios = Counter((lead(w) / lead(o)).quantize(Decimal("1e-6")) for o, w in got if lead(o) and lead(w) and abs(lead(w) / lead(o)) < Decimal("1e15"))
        like = sum(1 for o, w in got if len(str(w)) > 1 and len(str(o)) > 1 and (str(w).lower() in str(o).lower() or str(o).lower() in str(w).lower()))
        score = max(ratios.most_common(1)[0][1] if ratios else 0, like) / len(got)
        if score > best[0]:
            best = (score, c)
    return best[1] if best[0] >= 0.3 else None


def conversions(before, after, sql, tables, fills):
    """Findings for every new column that is filled from old ones."""
    out, back = [], {v: k for k, v in tables.items()}
    traced = set()

    def survives(a, sources):
        """True when every source column still holds its old values afterwards."""
        b = after.tables.get(tables.get(a.name))
        cols = map_columns(a, b, sql) if b else {}
        pairs = pair_rows(a, b, cols) if b else None
        return pairs is not None and all(c in cols and all(w is None or same(o[c], w[cols[c]], a.cols[c].type, b.cols[cols[c]].type) for o, w in pairs) for c in sources)

    for f in fills:
        b = after.tables.get(f.table)
        if b and isinstance(f.col, int):
            f.col = list(b.cols)[f.col] if f.col < len(b.cols) else None
            f.select = {list(b.cols)[i] if isinstance(i, int) and i < len(b.cols) else i: e for i, e in f.select.items()}
        a = before.tables.get(back.get(f.table)) if f.source == f.table or back.get(f.table) == f.source else before.tables.get(f.source)
        spot = f"{f.table}.{f.col}"
        if not b or f.col not in b.cols:
            if f.risky and any(f.names & set(t.cols) for t in before.tables.values()):
                out.append(Finding("VALUE", spot, f"Values are converted here, but the result could not be traced to a column that still exists.\nSQL at {f.stmt.where()}: {f.expr[:160]}", data=True))
            continue
        own = a is not None and back.get(f.table) == a.name
        cols = map_columns(a, b, sql) if own else {}
        if own and f.col in cols.values() and f.names & {f.col}:
            continue  # an old column rewritten in place; its rows are compared elsewhere
        sources = [c for c in a.cols if c in f.names] if a else []
        if own and f.bare and f.col in cols.values():
            continue
        if not sources:
            if f.risky and any(f.names & set(t.cols) for t in before.tables.values()) and f.col not in cols.values():
                traced.add((f.table, f.col))
                out.append(Finding("VALUE", spot, f"It is worked out from other tables, and that could not be shown to keep the values.\nSQL at {f.stmt.where()}: {f.expr[:160]}", data=True))
            continue
        traced.add((f.table, f.col))
        pairs = pair_rows(a, b, cols) if own else linked_rows(a, b, f.select)
        if f.bare and (pairs is None or all(w is None or same(o[sources[0]], w[f.col], a.cols[sources[0]].type, b.cols[f.col].type) for o, w in pairs)):
            if pairs is not None or holds(a.rows, sources[0]) >= holds(b.rows, f.col):
                continue
        lead = f"New values are worked out from {a.name}.{', '.join(sources)}"
        if pairs is None:
            out.append(Finding("VALUE", spot, f"{lead}. Old and new rows could not be matched, so this was not checked.\nSQL at {f.stmt.where()}: {f.expr[:160]}", data=True))
            continue
        values = [((o[sources[0]] if len(sources) == 1 else tuple(o[c] for c in sources)), w[f.col], id(o) in a.mine) for o, w in pairs if w is not None]
        out.append(judge(spot, lead, values, ", ".join(a.cols[c].type or "untyped" for c in sources), b.cols[f.col].type, ", ".join(sources), f.col, f, survives(a, sources)))
    for n, b in after.tables.items():
        a = before.tables.get(back.get(n))
        kept = set(map_columns(a, b, sql).values()) if a else set()
        for c, col in b.cols.items():
            vals = [r[c] for r in b.rows if r[c] is not None]
            if (n, c) in traced or c in kept or len(set(map(keyed, vals))) < 2 or col.auto or re.search(r"\(|current_", col.default or "", re.I) or all(re.fullmatch(r"[0-9a-fA-F-]{32,36}", str(v)) for v in vals):
                continue
            if a:
                src, pairs = a, pair_rows(a, b, map_columns(a, b, sql))
            else:
                src, pairs = next(((t, p) for t in before.tables.values() for p in [linked_rows(t, b, None)] if p), (None, None))
                if not src or c in b.pk or any(set(map(keyed, vals)) <= holds(src.rows, z) for z in src.cols):
                    continue
            pairs = [(o, w) for o, w in pairs or [] if w is not None]
            if any(all(same(o[z], w[c], src.cols[z].type, col.type) for o, w in pairs) for z in src.cols):
                continue
            z = likely_source(pairs, src, c)
            if z:
                out.append(judge(f"{n}.{c}", f"New values look to be worked out from {src.name}.{z}", [(o[z], w[c], id(o) in src.mine) for o, w in pairs], src.cols[z].type, col.type, z, c, kept=survives(src, [z])))
            else:
                out.append(Finding("VALUE", f"{n}.{c}", f"The migration fills this new column, but it was not clear from what, so the values were not checked. Examples: {', '.join(show(v) for v in vals[:4])}.", data=True))
    return out


def untried(fills, schema, engine):
    """The migration stopped, so conversions could only be read, not tried."""
    out = []
    for f in fills:
        t = schema.tables.get(f.source)
        cols = [c for c in t.cols if c in f.names] if t else []
        if f.risky and cols:
            out.append(Finding("VALUE", f"{f.table}.{f.col if isinstance(f.col, str) else f.expr[:30]}", f"This converts {', '.join(f'{c} ({t.cols[c].type or NO_TYPE})' for c in cols)}, "
                               f"and the migration stopped before the result could be seen.\nSQL at {f.stmt.where()}: {f.expr[:160]}", data=True))
            out[-1].fill = f
    return out


def compare_rules(a, b, cols, tables, sql, down):
    out, n = [], a.name
    add = lambda level, subject, text: out.append(Finding(level, subject, text))
    lost = {c for c in a.cols if c not in cols}
    back = {v: k for k, v in cols.items()}

    def old_names(text):
        for new, old in back.items():
            if new != old:
                text = re.sub(rf"(?<![\w'])[\"`\[]?{re.escape(new)}[\"`\]]?(?![\w'])", old, text, flags=re.I)
        return text

    # indexes, UNIQUE included
    left = [(i["unique"], squash(old_names(i["body"]))) for i in b.indexes]
    for i in a.indexes:
        key, label = (i["unique"], squash(i["body"])), ("UNIQUE rule on (" if i["unique"] else "Index on (") + i["body"].strip("()") + ")"
        if key in left:
            left.remove(key)
            continue
        if words(i["body"]) & lost:
            if words(i["body"]) & (set(a.cols) - lost):
                add("CHECK", n, f"{label} went away with a dropped column. Queries on the other columns may need a new one.")
        elif (not i["unique"], key[1]) in left and i["unique"]:
            add("PROBLEM", n, f"{label} is now an ordinary index, so duplicates are allowed.")
        elif b.pk and i["unique"] and [back.get(c, c) for c in b.pk] == i["cols"]:
            pass
        else:
            meant = i["name"] and i["name"].lower() in sql.gone
            add(("CHECK" if i["unique"] else "NOTE") if meant else "PROBLEM", n, f"{label} is gone" + (", dropped on purpose." if meant else "."))
    if down:
        for unique, body in left:
            add("PROBLEM", n, f"The down step leaves an index on ({body}) behind.")

    fk = lambda f, m, t: (tuple(m.get(c, c) for c in f["cols"]), t.get(f["ref"], f["ref"]))
    now = {fk(f, {}, {}): f["rule"] for f in b.fks}
    for f in a.fks:
        k, label = fk(f, cols, tables), f"Foreign key ({', '.join(f['cols'])}) to {f['ref']}"
        if set(f["cols"]) & lost or f["ref"] not in tables:
            if not set(f["cols"]) & lost:
                add("CHECK", n, f"{label} went away with that table.")
        elif k not in now:
            meant = f["name"] and f["name"].lower() in sql.gone
            points = next((r for c, r in now if c == k[0]), None)
            add("CHECK" if meant else "PROBLEM", n, f"{label} " + (f"now points at {points}." if points else "is gone" + (", dropped on purpose." if meant else ".")))
        elif now[k] != f["rule"]:
            add("CHECK", n, f"{label} changed from '{f['rule']}' to '{now[k]}'.")

    if down:
        was = {fk(f, cols, tables) for f in a.fks}
        for f in b.fks:
            if fk(f, {}, {}) not in was:
                add("PROBLEM", n, f"The down step leaves a foreign key ({', '.join(f['cols'])}) to {f['ref']} behind.")
        for t in b.triggers:
            if t not in a.triggers:
                add("PROBLEM", n, f"The down step leaves trigger {t} behind.")
        for c in b.checks[len(a.checks):]:
            add("PROBLEM", n, f"The down step leaves CHECK ({' '.join(c.split())[:80]}) behind.")

    checks = [squash(old_names(c)) for c in b.checks]
    missing = [c for c in a.checks if squash(c) not in checks and not words(re.sub(r"'[^']*'", "", c)) & lost]
    for c in missing:
        add("CHECK" if len(b.checks) >= len(a.checks) or any(g for g in sql.gone if "check" in g or n in g and "." not in g) else "PROBLEM", n,
            f"CHECK ({' '.join(c.split())[:80]}) is " + ("different now." if len(b.checks) >= len(a.checks) else "gone."))
    bodies = [squash(old_names(re.sub(r"(?i)\btrigger\s+\S+", "", s))) for s in b.triggers.values()]
    for t, s in a.triggers.items():
        if t not in b.triggers and squash(re.sub(r"(?i)\btrigger\s+\S+", "", s)) not in bodies:
            add("CHECK" if t.lower() in sql.gone else "PROBLEM", n, f"Trigger {t} is gone.")
    if a.pk and [cols.get(c) for c in a.pk] != b.pk:
        add("CHECK" if b.pk else "PROBLEM", n, f"Primary key ({', '.join(a.pk)}) is " + (f"now ({', '.join(b.pk)})." if b.pk else "gone."))
    if a.autoinc and not b.autoinc:
        add("CHECK", n, "AUTOINCREMENT is gone, so ids of deleted rows can be used again.")
    for x, y in cols.items():
        ca, cb, subject = a.cols[x], b.cols[y], f"{n}.{x}"
        if ca.default is not None and cb.default is None and not cb.auto and not cb.generated:
            meant = f"{n}.{x} default" in sql.gone
            add("NOTE" if meant else "PROBLEM" if cb.notnull else "CHECK", subject, f"Default {ca.default} is gone" + (", and the column is NOT NULL, so an insert that leaves it out now fails." if cb.notnull else "."))
        elif ca.default is not None and cb.default is not None and squash(ca.default) != squash(cb.default) and not ca.auto:
            add("CHECK" if not down else "PROBLEM", subject, f"Default changed from {ca.default} to {cb.default}.")
        elif down and ca.default is None and cb.default is not None:
            add("CHECK", subject, f"The down step leaves a default behind: {cb.default}.")
        if ca.notnull and not cb.notnull and x not in a.pk:
            add("NOTE" if f"{n}.{x} notnull" in sql.gone else "PROBLEM" if down else "CHECK", subject, "NOT NULL is gone.")
        elif cb.notnull and not ca.notnull and x not in a.pk:
            add("PROBLEM" if down else "CHECK", subject, "The down step leaves it NOT NULL." if down else "It is NOT NULL now. Old code that still writes NULL during the deploy will fail.")
        if squash(ca.type) != squash(cb.type):
            add("CHECK" if down else "NOTE", subject, f"Type went from {ca.type or 'none'} to {cb.type or 'none'}.")
        if cb.seq is not None and b.rows and ca.seq is not None:
            top = max((int(number(r[y])) for r in b.rows if number(r[y]) is not None), default=0)
            was = max((int(number(r[x])) for r in a.rows if number(r[x]) is not None), default=0)
            if cb.seq < top and ca.seq >= was:
                add("PROBLEM", subject, f"Its sequence is at {cb.seq} but the highest value is {top}, so new inserts will hit used ids. Add a setval.")
    if not down:
        for y, c in b.cols.items():
            if y not in back and c.notnull and c.default is None and not c.auto and not c.generated:
                add("CHECK", f"{n}.{y}", "New column is NOT NULL with no default. Old code still running during the deploy cannot insert.")
    return out


# ---------- why it failed ----------

def new_checks(stmts):
    """(name, expression) of every CHECK in the new SQL."""
    out = []
    for s in stmts:
        if re.match(r"(create\s+(temp\w*\s+)?table|alter\s+table)\b", s.mask, re.I):
            for m in re.finditer(rf"(?:\bconstraint\s+({NAME})\s+)?\bcheck\s*\(", s.clean, re.I):
                out.append((bare(m.group(1) or ""), " ".join(balanced(s.clean, m.end() - 1).split())))
    return out


def explain(fail, schema, assumed, checks=()):
    """Turn an error into (table, columns, assumption) when awkward data caused it."""
    e, stmt = fail.text, fail.stmt.mask if fail.stmt else fail.text
    named = [t for t in schema.tables.values() if re.search(rf"(?<![\w.]){re.escape(t.name.split('.')[-1])}(?!\w)", stmt, re.I)] or list(schema.tables.values())

    def owner(table, cols):
        t = schema.tables.get((table or "").lower())
        if t and all(c in t.cols for c in cols):
            return t
        return next((t for t in named if all(c in t.cols for c in cols)), None)

    def answer(t, cols, what):
        key = (t.name, tuple(cols), what)
        return None if key in assumed else key

    m = re.search(r"NOT NULL constraint failed: (\S+)\.(\w+)", e) or re.search(r'column "([^"]+)" of relation "([^"]+)" contains null', e) or re.search(r'null value in column "([^"]+)"(?: of relation "([^"]+)")?', e)
    if m:
        table, col = (m.group(1), m.group(2)) if e.find("constraint failed") >= 0 else (m.group(2), m.group(1))
        t = owner(table, [col.lower()])
        return answer(t, [col.lower()], "notnull") if t and not t.cols[col.lower()].notnull else None
    m = re.search(r"UNIQUE constraint failed: ([^\n]+)", e)
    p = re.search(r"Key \((.+?)\)=\(.*?\) (is duplicated|already exists)", e, re.S)
    if m or p:
        if p:
            raw, table = p.group(1), None
        else:
            raw, table = m.group(1), None
            if raw.startswith("index "):
                raw = stmt[stmt.find("("):]
            else:
                table, raw = raw.split(".")[0], ",".join(x.split(".")[-1] for x in raw.split(","))
        t = owner(table, [])
        t = owner(table, [x.strip().strip('"').lower() for x in raw.split(",")]) or next((t for t in named if words(raw) & set(t.cols)), t)
        if not t:
            return None
        cols = [c for c in t.cols if c in words(raw)]
        if not cols:
            return None
        if any(i["unique"] and set(i["cols"]) <= set(cols) for i in t.indexes) or set(t.pk) <= set(cols) and t.pk:
            if not re.search(r"\b(lower|upper|[lrb]?trim|substr\w*|left|replace|cast|nocase|citext|type)\b|::", stmt, re.I):
                return None  # the rule was already there, so the migration itself makes the duplicates
            return next((k for c in cols for k in [answer(t, [c], "plain")] if k), None)
        return answer(t, cols, "unique") or next((k for c in cols for k in [answer(t, [c], "plain")] if k), None)
    m = re.search(r'violates foreign key constraint "[^"]*"\s*DETAIL:\s*Key \(([^)]+)\)', e)
    if m:
        cols = [x.strip().strip('"').lower() for x in m.group(1).split(",")]
        table = re.search(r'on table "([^"]+)"', e)
        t = owner(table and table.group(1), cols)
        return answer(t, cols, "linked") if t and len(cols) == 1 else None
    m = re.search(r'CHECK constraint failed: ([^\n]+)|check constraint "([^"]+)"', e)
    if m:
        said = m.group(1) or m.group(2)
        for name, expr in sorted(checks, key=lambda c: not (c[0] == said.lower() or squash(c[1]) == squash(said))):
            names = words(re.sub(r"'(?:[^']|'')*'", "", expr))
            for t in named:
                k = names & set(t.cols) and answer(t, [expr], "check")
                if k:
                    return k
    if re.search(r"CHECK constraint failed|check constraint .* is violated|violates check constraint|value too long|out of range|invalid input syntax|invalid input value for enum|cannot store", e, re.I):
        for t in named:
            cols = [c for c in t.cols if c in words(re.sub(r"\bfrom\b.*", "", stmt, flags=re.I) if "check" not in e.lower() else e + " " + " ".join(balanced(stmt, x.end() - 1) for x in re.finditer(r"\bcheck\s*\(", stmt, re.I)))]
            for c in cols:
                k = None if t.cols[c].labels else answer(t, [c], "plain")
                if k:
                    return k
    return None


def query(key, schema, refs, error=""):
    t, cols, what = key
    c = ", ".join(cols)
    if what == "check":
        return f"SELECT count(*) FROM {t} WHERE NOT ({cols[0]});"
    if what == "notnull":
        return f"SELECT count(*) FROM {t} WHERE {c} IS NULL;"
    if what == "unique":
        m = re.search(r"Key \((.+?)\)=\(", error)
        if m or "UNIQUE constraint failed: index" in error:
            c = m.group(1) if m else ", ".join(f"lower({x})" for x in cols)
        return f"SELECT {c}, count(*) FROM {t} WHERE {' AND '.join(x + ' IS NOT NULL' for x in cols)} GROUP BY {c} HAVING count(*) > 1;"
    if what == "linked":
        ref, col = parent(schema, refs, schema.tables[t], cols[0]) or ("PARENT", "id")
        return f"SELECT count(*) FROM {t} WHERE {c} IS NOT NULL AND {c} NOT IN (SELECT {col} FROM {ref} WHERE {col} IS NOT NULL);"
    if "too long" in error:
        return f"SELECT max(length({c})) FROM {t};"
    if "out of range" in error:
        return f"SELECT min({c}), max({c}) FROM {t};"
    return f"SELECT DISTINCT {c} FROM {t} LIMIT 100;"


SAYS = {"notnull": "has NULLs", "unique": "has duplicates", "linked": "points at rows that do not exist", "plain": "holds awkward values (empty, long, odd case, very large, or text outside a list)"}


# ---------- questions for the real database ----------

class Asker:
    """Writes SELECTs for the old schema and keeps only those that run on the throwaway copy."""

    def __init__(self, db, handle, schema, stmts, fills, refs):
        self.db, self.handle, self.schema, self.stmts, self.fills, self.refs = db, handle, schema, stmts, fills, refs

    def works(self, sql):
        if re.search(VOLATILE, sql, re.I) or not re.match(r"select\b", sql, re.I) or ";" in split(sql)[0].mask.rstrip(";"):
            return False
        return self.db.asks(self.handle, sql)

    def keep(self, *options):
        return [q for q in options if q and self.works(q)][:2]

    def real(self, n):
        t = self.schema.tables[n]
        return t.sql_name.replace('"public".', "") if re.search(r"[A-Z ]", t.sql_name) else n

    def gone(self, n):
        """Conditions that select the rows which will disappear from this table."""
        for s in self.stmts:
            c = s.clean.strip().rstrip(";")
            m = re.match(rf"delete\s+from\s+(?:only\s+)?({NAME})(.*)", c, re.I | re.S)
            if m and bare(m.group(1)) == n:
                parts = pieces(m.group(2), "where")
                using = pieces(parts[0], "using")
                cond = pieces(re.sub(r"^where\s", "", parts[1], flags=re.I), "returning")[0].strip() if len(parts) > 1 else "1 = 1"
                alias = re.sub(r"^\s*as\s", " ", using[0], flags=re.I).strip()
                yield alias, f"EXISTS (SELECT 1 FROM {using[1][5:].strip()} WHERE {cond})" if len(using) > 1 else cond
            m = re.match(rf"truncate\s+(?:table\s+)?(?:only\s+)?({NAME})", c, re.I)
            if m and bare(m.group(1)) == n:
                yield "", "1 = 1"
            m = re.match(r"insert\b.*?\bselect\b(.*)", c, re.I | re.S)
            if m:
                got = pieces(m.group(1), "from")
                parts = pieces(got[1], "where") if len(got) > 1 else []
                src = re.fullmatch(rf"from\s+({NAME})(?:\s+(?:as\s+)?(\w+))?\s*", parts[0], re.I) if len(parts) > 1 else None
                if src and bare(src.group(1)) == n:
                    cond = pieces(parts[1][5:], "group|order|limit|on")[0].strip()
                    yield src.group(2) or "", f"CASE WHEN {cond} THEN 0 ELSE 1 END = 1"

    def deleted(self, n, children=()):
        for alias, cond in self.gone(n):
            name = f"{self.real(n)} {alias}".strip()
            got = self.keep(f"SELECT count(*) FROM {name} WHERE {cond};", f"SELECT * FROM {name} WHERE {cond} LIMIT 20;")
            t = self.schema.tables[n]
            for child, col, key in children:
                pick = f"{alias}.{key}" if alias else key
                got += self.keep(f"SELECT count(*) FROM {self.real(child)} WHERE {col} IN (SELECT {pick} FROM {name} WHERE {cond});")
            yield from got

    def converted(self, n, col, fill=None):
        """Old and new values side by side, grouped by shape, straight from the real rows."""
        t = self.schema.tables.get(n)
        if not t:
            return []
        name, cols = self.real(n), [c for c in t.cols if fill and c in fill.names] or ([col] if col in t.cols else [])
        if not cols:
            return []
        old = " || ' | ' || ".join(cols) if len(cols) > 1 else cols[0]
        c, new = cols[0], f"({fill.expr})" if fill else None
        text = f"CAST({c} AS TEXT)"
        shape = f"regexp_replace({text}, '[0-9]', '9', 'g')" if self.db.kind == "postgres" else functools.reduce(lambda q, d: f"replace({q}, '{d}', '9')", "012345678", text)
        typed = t.cols[c].type
        plain = [f"SELECT DISTINCT {old} AS old_value" + (f", {new} AS new_value" if new else "") + f" FROM {name} WHERE {c} IS NOT NULL LIMIT 100;"]
        if PERSON.search(c) and new:
            return self.keep(f"SELECT count(*) FROM {name} WHERE {c} <> '' AND ({new} IS NULL OR {new} = '');") + self.keep(*plain)
        if re.search(r"char|text|clob|string|date|^$", typed, re.I):
            return self.keep(f"SELECT {shape} AS shape, count(*) AS how_many, min({c}) AS example" + (f", {new} AS becomes" if new and len(cols) == 1 and self.db.kind == "sqlite" else "") + f" FROM {name} WHERE {c} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 50;",  # SQLite takes the bare column from the row that holds the min
                             f"SELECT {shape} AS shape, count(*) AS how_many, min({c}) AS example FROM {name} WHERE {c} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 50;")[:1] + self.keep(*plain)
        if re.search(r"numeric|decimal|real|double|float", typed, re.I):
            return self.keep(f"SELECT count(*) FROM {name} WHERE {c} <> round({c});") + self.keep(*plain)
        return self.keep(*plain)

    def children(self, n):
        """(table, column, parent key) for each link that points at this table, declared or not."""
        for ct in self.schema.tables.values():
            for f in ct.fks:
                if f["ref"] == n and len(f["cols"]) == 1 and len(f["refcols"]) == 1:
                    yield ct.name, f["cols"][0], f["refcols"][0]
            declared = {c for f in ct.fks for c in f["cols"]}
            for c in ct.cols:
                hit = parent(self.schema, self.refs, ct, c) if c not in declared else None
                if hit and hit[0] == n:
                    yield ct.name, c, hit[1]


def follow_lost_rows(results, found, before, after, sql, tables, asker):
    """Tie rows that point at a deleted row to that delete, so they read as one finding."""
    for f in results:
        if not f.lost:
            continue
        hit = []
        for child, col, key in asker.children(f.subject):
            keys = {keyed(x[key]) for x in f.lost}
            b = after.tables.get(tables.get(child))
            cols = map_columns(before.tables[child], b, sql) if b else {}
            if col not in cols:
                continue
            left = [x for x in b.rows if x[cols[col]] is not None and keyed(x[cols[col]]) in keys]
            if left:
                hit.append((child, col, key))
                f.text += f"\nThat leaves {plural(len(left), 'row')} in {child} whose {col} points at a deleted row"
                alive = {tuple(keyed(x[cols[c]]) for c in before.tables[child].pk if c in cols) for x in left}
                t = before.tables[child]
                mine = [x for x in t.rows if id(x) in t.mine and tuple(keyed(x[c]) for c in t.pk if c in cols) in alive and keyed(x[col]) in keys]
                f.text += ". From your seed file:" + name_rows(t, mine) if mine else "."
        for g in [g for g in found if g.parent == f.subject]:
            found.remove(g)
        f.queries = list(asker.deleted(f.subject, hit))


def add_queries(found, asker):
    for f in found:
        if f.queries or not f.data or f.level == "NOTE" or "After up then down" in f.text or f.subject.startswith("The down"):
            continue
        n, _, col = f.subject.rpartition(".")
        if f.fill:
            f.queries = asker.converted(f.fill.source, col, f.fill)
        elif n in asker.schema.tables and col in asker.schema.tables[n].cols:
            if "Column is gone" in f.text:
                f.queries = asker.keep(f"SELECT count(*) FROM {asker.real(n)} WHERE {col} IS NOT NULL;")
            else:
                own = next((x for x in asker.fills if x.source == n and x.col == col and x.names & {col} and not x.bare), None)
                f.queries = asker.converted(n, col, own)


# ---------- PostgreSQL locks, read from the SQL ----------

def locks(stmts, fresh):
    out, not_valid = [], set()
    add = lambda s, text: out.append(Finding("CHECK", s.where(), text))
    for s in stmts:
        m = s.mask
        x = re.match(rf"create\s+(?:unique\s+)?index\s+(?!concurrently)(?:if\s+not\s+exists\s+)?(?:{NAME}\s+)?on\s+(?:only\s+)?({NAME})", m, re.I)
        if x and bare(x.group(1)) not in fresh:
            add(s, f"CREATE INDEX without CONCURRENTLY blocks writes to {bare(x.group(1))} until the index is built.")
        x = re.match(rf"(?:update\s+(?:only\s+)?({NAME})\s.*\bset\b|delete\s+from\s+({NAME}))", m, re.I)
        if x and not re.search(r"\bwhere\b", m, re.I) and bare(x.group(1) or x.group(2)) not in fresh:
            add(s, f"This touches every row of {bare(x.group(1) or x.group(2))} in one go. On a big table do it in batches, outside the schema change.")
        for pat, text in ((r"^(vacuum\s*\(?\s*full|cluster\b)", "This locks the whole table while it rewrites it."), (r"^reindex\b(?!.*concurrently)", "REINDEX without CONCURRENTLY blocks writes."),
                          (r"^refresh\s+materialized\s+view\s+(?!concurrently)", "REFRESH without CONCURRENTLY blocks reads of the view."), (r"^lock\s", "This takes a table lock by hand."),
                          (r"^do\s+\$\$", "The lock check does not read inside DO blocks.")):
            if re.search(pat, m, re.I):
                add(s, text)
        x = re.match(rf"alter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?({NAME})\s+(.*)", m, re.I)
        if not x or bare(x.group(1)) in fresh:
            continue
        table = bare(x.group(1))
        depth, parts = 0, [""]
        for ch in x.group(2).rstrip(";"):
            depth += {"(": 1, ")": -1}.get(ch, 0)
            if ch == "," and not depth:
                parts.append("")
            else:
                parts[-1] += ch
        for p in (p.strip() for p in parts):
            rule = re.match(rf"add\s+(?:constraint\s+({NAME})\s+)?(foreign\s+key|check|unique|primary\s+key|exclude)\b", p, re.I)
            if rule:
                kind = " ".join(rule.group(2).upper().split())
                if kind in ("FOREIGN KEY", "CHECK"):
                    if re.search(r"\bnot\s+valid\b", p, re.I):
                        not_valid.add((s.file, bare(rule.group(1) or "")))
                    else:
                        add(s, f"Adding a {kind} without NOT VALID checks every row of {table} while holding a lock. Add it NOT VALID, then VALIDATE CONSTRAINT in a later migration.")
                elif not re.search(r"\busing\s+index\b", p, re.I):
                    add(s, f"Adding {kind} builds an index on {table} under a full lock. Build a unique index CONCURRENTLY first, then add it USING INDEX.")
            elif re.match(r"add\b", p, re.I):
                if re.search(VOLATILE, p, re.I) or re.search(r"\b(small|big)?serial\b|\bas\s+identity\b|\)\s*stored\b", p, re.I):
                    add(s, f"This new column needs a different value in each row, so {table} is rewritten under a full lock. Add it empty, then fill it in batches.")
                elif re.search(r"\breferences\b", p, re.I) and re.search(r"\bdefault\b(?!\s+null\b)", p, re.I):
                    add(s, f"The new column's foreign key is checked on every row of {table} under a lock.")
            elif re.search(r"\bset\s+not\s+null\b", p, re.I):
                add(s, f"SET NOT NULL reads all of {table} under a full lock, unless a validated CHECK (column IS NOT NULL) already exists.")
            elif re.match(rf"alter\s+(?:column\s+)?{NAME}\s+(?:set\s+data\s+)?type\b", p, re.I):
                add(s, f"A type change can rewrite {table} under a full lock.")
            elif re.match(r"validate\s+constraint\b", p, re.I) and (s.file, bare(p.split()[2])) in not_valid:
                add(s, "VALIDATE in the same file as NOT VALID gains nothing if the file runs in one transaction. Put it in a later migration.")
    return out


# ---------- half-finished migrations ----------

DESTROYS = re.compile(rf"^(drop\s+(table|index|trigger|view)|truncate|delete\s+from|update|alter\s+table\s+.*\b(drop\s+(column\s+)?|rename\b|type\b))", re.I)
CAN_FAIL = re.compile(r"^(insert\b.*\bselect\b|update\b|delete\b|create\s+unique|with\b|do\b|alter\s+table\s+.*\b(set\s+not\s+null|type|unique|primary\s+key|check|foreign\s+key|references|not\s+null|validate)\b)", re.I)


def half_done(stmts, wrapped, certain):
    """Warn when a step that data can stop comes after one that cannot be undone, with no transaction round both."""
    inside, done, pending, added = False, None, None, set()
    for s in stmts:
        if re.match(r"(begin|start\s+transaction)\b", s.mask, re.I):
            inside = True
        elif re.match(r"(commit|end)\b", s.mask, re.I):
            inside, done, pending = False, done or pending, None
        elif re.match(r"rollback\b", s.mask, re.I):
            inside, pending = False, None
        elif not wrapped or certain:
            if done and CAN_FAIL.match(s.mask):
                lead = "This file runs without a transaction" if certain or inside else "Nothing in this file opens a transaction, so unless your tool does"
                return [Finding("CHECK", s.where(), f"{lead}{':' if certain or inside else ','} if this statement fails, line {done.line} ({' '.join(done.mask.split()[:3])}) has already happened. "
                                "The database is left half migrated, and running the file again can fail too. Put both in one transaction, or do the risky step first.")]
            added |= {bare(x) for x in re.findall(rf"\badd\s+(?:column\s+)?(?:if\s+not\s+exists\s+)?({NAME})", s.mask, re.I)}
            fresh = re.match(r"update\b", s.mask, re.I) and {f.col for f in trace_fills([s], Sql([s]))} <= added
            if DESTROYS.match(s.mask) and not fresh:
                if inside:
                    pending = pending or s
                else:
                    done = done or s
    return []


# ---------- old code that still uses a name ----------

STRINGS = re.compile(r'"""(.*?)"""|\'\'\'(.*?)\'\'\'|`([^`]*)`|"((?:\\.|[^"\\\n])*)"|\'((?:\\.|[^\'\\\n])*)\'', re.S)


def camel(name):
    return re.sub(r"_(\w)", lambda m: m.group(1).upper(), name)


def mentions(path, text, table, col):
    """Lines that use a table or its column: (sure, unsure). A bare word, such as a parameter called amount, is neither."""
    single = re.sub(r"ies$", "y", table) if table.endswith("ies") else re.sub(r"s$", "", table)
    either = lambda *names: "(?:" + "|".join(sorted({re.escape(n) for n in names}, key=len, reverse=True)) + ")"
    model = either(*(n[:1].upper() + n[1:] for n in (camel(single), camel(table))))
    quoted = rf"[\"'`\[]?{re.escape(table)}[\"'`\]]?(?![\w.-])"
    sql = re.compile(rf"\b(?:from|join|into|update|table|references|only|on)\s+(?:[\w\"`\[\]]+\.)?{quoted}|,\s*{quoted}\s+(?:where|join|on)\b", re.I)
    owner = re.compile(rf"(?:__tablename__|db_table|table_?name|@Table|@Entity|\btable)\b\W[^\n]{{0,30}}[\"'`]{re.escape(table)}[\"'`]|\b(?:class|model|struct|interface|import)\b[^\n]*\b{model}\b|\b{model}\s*[.(]"
                       rf"|\(\s*[\"'`]{re.escape(table)}[\"'`]|:{re.escape(table)}\b|\b(?:prisma|db|tx)\.{either(camel(single), camel(table))}\b")
    sure, unsure = set(), set()
    line = lambda at: text.count("\n", 0, at) + 1
    spans = [(0, text)] if path.endswith(".sql") else [(m.start(m.lastindex), m.group(m.lastindex)) for m in STRINGS.finditer(text) if m.lastindex]
    spans = [(at + m.start(), m.group()) for at, s in spans for m in re.finditer(r"[^;]+", s) if sql.search(m.group())]
    if not col:
        sure = {line(at + m.start()) + m.group().count("\n") for at, s in spans for m in sql.finditer(s)}
        unsure = {line(m.start()) for m in owner.finditer(text)}
        return sure, unsure - sure
    names = either(col, camel(col))
    for at, s in spans:
        sure |= {line(at + m.start()) for m in re.finditer(rf"(?<!\w){names}(?!\w)", s)}
    sure |= {line(m.start()) for m in re.finditer(rf"(?<!\w)(?:{re.escape(table)}|{model})\.{names}(?!\w)", text)}
    # user.phone, new_user.phone and users[0].phone are most often a row of users.
    unsure = {line(m.start()) for m in re.finditer(rf"(?:\b|_){either(single, table, camel(single), camel(table))}(?:\[\w+\])?\??\.{names}(?![\w(])", text)}
    if spans or owner.search(text):
        unsure |= {line(m.start()) for m in re.finditer(rf"\.{names}(?![\w(])|[\"'`]{names}[\"'`]|:{names}\b", text)}
    if owner.search(text):
        unsure |= {line(m.start(1)) for m in re.finditer(rf"^[ \t]+({names})\??[ \t]*(?:[:=]|\w+[ \t]*(?:@|$))", text, re.M)}
    return sure, unsure - sure


def code_uses(repo, base, folder, names):
    """List places in the code that use a dropped or renamed table or column."""
    out = []
    skip = re.compile(r"(^|/)(migrations?|migrate|versions|node_modules|vendor|dist|\.git|\.nobluff)/|\.(md|lock|svg|min\.js|map|csv)$|(^|/)(schema|structure)\.(sql|rb)$|package-lock\.json$")
    inside = git("rev-parse", "--is-inside-work-tree", cwd=repo)
    refs = ([base] if base and inside else []) + [None]
    for table, col in names:
        short = table.split(".")[-1]
        word = col or short
        if len(word) < 3:
            continue  # too short to search for
        single = camel(re.sub(r"ies$", "y", short) if short.endswith("ies") else re.sub(r"s$", "", short))
        needles = [word, camel(word)] + ([] if col else [single[:1].upper() + single[1:]])
        for ref in refs:
            hits = [], []
            for path, text in code_files(repo, ref, skip, folder, *needles):
                for found, lines in zip(hits, mentions(path, text, short, col)):
                    found.extend(f"{path}:{i}" for i in sorted(lines))
            who = f"Code at {ref}" if ref else "Code in the working folder"
            for found, says, end in zip(hits, ("still uses it", "may still use it"), ("Running copies break the moment the migration lands.", "Open these lines to see whether they mean this " + ("column." if col else "table."))):
                if found:
                    more = f" and {len(found) - 4} more" if len(found) > 4 else ""
                    out.append(Finding("CHECK", f"{table}.{col}" if col else table, f"{who} {says}: {', '.join(found[:4])}{more}. {end}"))
    return out


def code_files(repo, ref, skip, folder, *needles):
    if git("rev-parse", "--is-inside-work-tree", cwd=repo):
        args = ["grep", "-I", "-l", "-F"] + [x for n in set(needles) for x in ("-e", n)] + ([ref] if ref else ["--untracked"])
        names = [x[len(ref) + 1:] if ref else x for x in (git(*args, cwd=repo) or "").splitlines()]
    else:
        names = []
        for root, dirs, files in os.walk(repo):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            names += [os.path.relpath(os.path.join(root, f), repo) for f in sorted(files)]
    for n in names:
        p = Path(repo) / n
        if skip.search(n) or (folder and folder.resolve() in p.resolve().parents):
            continue
        try:
            if ref:
                text = git("show", f"{ref}:./{n}", cwd=repo) or ""
            elif p.stat().st_size > 1000000:
                continue
            else:
                text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(w in text for w in needles):
            yield n, text


# ---------- commands from other tools ----------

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


def spoiled_by(safe, *texts):
    """Say so when a left-out variable may explain a failure."""
    names = safe.missing(*texts)
    if names:
        print(f"\nCOULD NOT CHECK: the output names {', '.join(names)}, which was not passed on, so this may not be a real problem. Pass a test value: --env {names[0]}=test")
    return bool(names)


def cannot(message):
    raise CannotCheck(message)


# ---------- keeping commands on the throwaway database ----------

DB_WORD = {"DB", "DATABASE", "PG", "POSTGRES", "POSTGRESQL", "PSQL", "MYSQL", "MARIADB", "MSSQL", "SQLALCHEMY", "SQLITE", "ORACLE", "MONGO", "MONGODB", "JDBC",
           "DATASOURCE", "GOOSE", "FLYWAY", "RDS", "SQL", "TYPEORM", "CLICKHOUSE", "SNOWFLAKE", "REDSHIFT", "COCKROACH", "WAREHOUSE"}
WHERE_WORD = {"HOST", "HOSTNAME", "HOSTADDR", "SERVER", "ADDR", "ADDRESS", "URL", "URI", "DSN", "NAME", "DATABASE", "DBNAME", "DBSTRING", "PATH", "FILE", "SOCKET",
              "INSTANCE", "ENDPOINT", "CONNECTION", "SERVICE", "STRING"}
DB_URL = re.compile(r"\b(?:postgres(?:ql)?|psql|pgsql|postgis|mysql2?|mariadb|sqlserver|mssql|oracle|cockroach(?:db)?|redshift|mongodb)(?:\+\w+)*:(?:thin:@)?//(?:[^\s'\"@/]*@)?(\[[^\]]*\]|[^\s/'\"?;,)`]*)", re.I)
TCP = re.compile(r"@(?:tcp|unix)\(([^)]*)\)", re.I)
DSN_HOST = re.compile(r"\b(?:host|hostaddr|server|data source)=([^\s;'\"]+)(?=\s*;|\s+\w+\s*=)", re.I)
LITE_FILE = re.compile(r"(?:sqlite(?:\+\w+)?:(?:///)?|file:(?://)?|(?<![\w/.:})$]))((?:~|\$HOME)?/[^\s'\"?;,:<>|`{}$*]*\.(?:db3?|sqlite3?|s3db|duckdb))\b", re.I)
SETTING = re.compile(r"(?<![\w.$-])[\"']?(\w*?(?:host(?:name|addr)?|server(?:name)?))[\"']?\s*(?:=>|:=|[:=])\s*([\"']?)([\w.-]+|\[[\w:]+\])(?![\w(\[])", re.I)
NEAR_DB = re.compile(r"database|db_?name|adapter|dialect|\bengine\b|psycopg|postgres|mysql|mariadb|sequelize|knex|\b5432\b|\b3306\b", re.I)
STACK = re.compile(r"backends\.(?:postgresql|mysql|oracle)|\b(?:adapter|dialect|client|driver)[\"']?\s*[:=]\s*[\"']?(?:postgres\w*|pg|mysql2?|mariadb|mssql|oracledb)\b", re.I)
CODE = re.compile(r"\.(py|[cm]?[jt]sx?|rb|exs?|php|go|java|kt|cs|prisma)$")
ELSEWHERE = re.compile(r"(?:^|[;&|(]|\bsudo\s)\s*(ssh|docker(?:-compose)?|podman|kubectl|heroku|fly(?:ctl)?|mysql\w*|mariadb\w*)\s")
LIVE_MODE = re.compile(r"(^|[._-])(prod|production|live|staging)($|[._-])", re.I)
HERE = re.compile(r"(localhost|127(\.\d+){3}|\[?::1\]?|0\.0\.0\.0|db|database|postgres|postgresql|mysql|mariadb|)$", re.I)


def names_place(name):
    """Whether a variable, by its name, says which database to use."""
    parts = name.upper().split("_")
    if "SQL" in parts and not set(parts) & (DB_WORD - {"SQL"}):  # SQL_FILE is most often a query
        parts = [p for p in parts if p not in ("FILE", "PATH", "STRING", "NAME")]
    return bool(re.match(r"(PG(HOST|HOSTADDR|DATABASE|SERVICE|SERVICEFILE)|DB(HOST|NAME|URL|URI|PATH|FILE|DSN)|DSN)$", name, re.I)
                or DB_WORD & set(parts) and any(w in WHERE_WORD for i, w in enumerate(parts) if i or w not in DB_WORD))


def host_of(text):
    return text if text.startswith("[") else re.sub(r":\d*$", "", text)


def urls_in(text):
    """Position and host of each database address with a fixed host. Never returns the login part."""
    for rx in (DB_URL, TCP, DSN_HOST):
        for m in rx.finditer(text):
            host = host_of(m.group(1))
            if not re.search(r"[${}%<]", host) and not re.match(r"host(name)?$", host, re.I):
                yield m.start(), host


def files_in(text):
    """Position and path of each absolute SQLite file that exists, or could be made."""
    for m in LITE_FILE.finditer(text):
        p = Path(os.path.expanduser(re.sub(r"^\$HOME", "~", re.sub(r"^/+", "/", m.group(1)))))
        if p.exists() or p.parent.is_dir() and str(p.parent) != "/":
            yield m.start(1), p


def hide(cmd):
    """A command as it can be printed, without a login."""
    return re.sub(r"(\b\w*pass\w*=|--password[= ])\S+", r"\1...", re.sub(r"[^\s/'\"=]+:[^\s@]*@", "...@", cmd), flags=re.I)


class Guard:
    """Looks for any way a command could reach a database other than the throwaway one. When unsure, it refuses."""

    def __init__(self, safe, engine, specs, trust):
        self.safe, self.src, self.names, self.trust, self.with_env = safe, Path(safe.root), [n for n, _ in specs], trust, safe.with_env
        self.known = set(self.names) | ({"PGHOST", "PGDATABASE"} if engine == "postgres" else set())
        self.mine = re.compile(r"\b(?:%s)\b" % "|".join(map(re.escape, self.names)))

        # DATABASE_URL=postgres://localhost/dev replaces our value. DATABASE_URL ?= and ${DATABASE_URL:-...} do not.
        self.sets = re.compile(self.mine.pattern + r"[\"'\])]*\s*(?::=|=|:)\s*[\"']?$")

    def check(self, commands, specs, kept):
        for name, form in specs:
            fields = re.findall(r"{(\w+)}", form)
            bad = next((h for _, h in urls_in(form)), None)
            if bad is not None or any(files_in(form)) or names_place(name) and not fields and not re.match(r"(localhost|127\.0\.0\.1|::1)$", form):
                raise CannotCheck(f"--env {name} does not point at the throwaway database. Use a field, such as {name}={{url}}")
        for k in kept:
            if names_place(k) or any(urls_in(os.environ.get(k, ""))):
                raise CannotCheck(f"--keep-env {k} could lead to a real database. Set it instead, such as --env {k}={{url}}")
        for cmd in filter(None, commands):
            self.command(cmd)
        if not self.trust:
            self.environment()
            self.config()

    def command(self, cmd):
        why = None
        if any(urls_in(cmd)):
            why = f"names a database ({next(urls_in(cmd))[1] or 'this machine'})"
        elif any(files_in(cmd)):
            why = f"names a database file ({next(files_in(cmd))[1]})"
        elif ELSEWHERE.search(cmd):
            why = f"runs {ELSEWHERE.search(cmd).group(1)}, which does not stay in the throwaway database"
        elif re.search(r"\bpsql\b", cmd) and not re.search(r"\$\{?\w", cmd):
            why = "runs psql without the variable that holds the throwaway database"
        elif re.search(r"\b(psql|pg_\w+|dropdb|createdb)\b.*\s(-h|--host|-d|--dbname)[ =]?['\"]?[^\s$'\"]", cmd):
            why = "gives a fixed host or database name"
        for m in re.finditer(r"(?<![\w$])([A-Za-z_]\w*)=(['\"]?[^\s'\"]*)", cmd):
            if names_place(m.group(1)) and "$" not in m.group(2):
                why = f"sets {m.group(1)} itself"
        full = re.sub(r"\$\{?HOME\b\}?|(?<![\w./~-])~(?=/|$|[\s;&|)])", lambda m: os.path.expanduser("~"), cmd)
        for word in re.split(r"[\s;&|()'\"=<>:,]+", full):
            if word.startswith("/") and self.safe.under(os.path.realpath(word), self.safe.root):
                why = "points into the real project folder, not the copy. Use a relative path"
        if why:
            raise CannotCheck(f"the command '{hide(cmd)[:200]}' {why}. It was not run")

    def environment(self):
        for k, v in sorted(os.environ.items()):
            if k in self.known or re.match(r"PG[A-Z]+$", k) or re.match(r"\w*_?proxy$", k, re.I):
                continue
            if names_place(k) or any(urls_in(v)):
                raise CannotCheck(f"{k} is set in your environment and may name a real database, so nothing was run. If the command reads it, add --env {k}={{url}} (or {{host}}, {{db}}, {{path}}). If it does not, unset it or pass --trust-config")
            if re.search(r"(ENV|ENVIRONMENT|STAGE|PROFILE|PROFILES_ACTIVE|SETTINGS_MODULE|MODE)$", k) and LIVE_MODE.search(v):
                raise CannotCheck(f"{k}={v[:60]} is set, so the command may load the settings of a real system. Nothing was run. Set it with --env {k}=...")

    def config(self):
        texts, alias = {}, set()
        for p in project_files(self.safe, r"\.(ini|cfg|toml|ya?ml|json|py|[cm]?[jt]sx?|rb|conf|cnf|prisma|exs?|php|go|java|kt|cs|properties|xml|sh|env|sql)$|^(Makefile|Rakefile|Procfile|justfile|\.sequelizerc)$" + (r"|^\.env" if self.with_env else "")):
            if self.safe.ENV_FILE.match(p.name) and not self.with_env or re.match(r"\.env\.(example|sample|template)$", p.name) or re.search(r"(^|[-.])lock\b", p.name):
                continue
            try:
                texts[p] = p.read_text(encoding="utf-8", errors="replace") if p.stat().st_size < 1000000 else ""
            except OSError:
                continue
        for text in texts.values():  # SQLALCHEMY_DATABASE_URI = os.environ["DATABASE_URL"] is another name for ours
            for line in text.splitlines():
                m = re.match(r"\s*(?:export\s+)?(?:const\s+|let\s+|var\s+)?([A-Z][A-Z0-9_]+)\s*[:=]", line)
                if m and self.mine.search(line[m.end():]):
                    alias.add(m.group(1))
        for p, text in texts.items():
            for at, path in files_in(text):
                self.stop(p, text, at, f"names a real-looking database ({path})")
            other = re.search(r"compose[\w.-]*\.ya?ml$|^Dockerfile|^\.gitlab-ci", p.name) or ".github" in p.parts or p.suffix == ".sql"  # not settings of this project's own code
            m = p.suffix == ".sql" and re.search(r"^\s*\\c(onnect)?\s+\S|\bdblink\w*\s*\(", text, re.M | re.I)
            if m:
                self.stop(p, text, m.end(), "connects to another database")
            for at, host in urls_in(text):
                if not HERE.match(host):
                    self.stop(p, text, at, f"names a real-looking database ({host})")
                elif not other and (self.sets.search(text[text.rfind("\n", 0, at) + 1:at]) or not self.mine.search(self.near(text, at, 2))):
                    self.stop(p, text, at, f"names a database on this machine ({host or 'local socket'})")
            if other:
                continue
            for m in SETTING.finditer(text):
                name, quote, host = m.groups()
                around = self.near(text, m.start(), 8)
                if CODE.search(p.name) and not quote or re.match(r"(true|false|null|none|nil|\d+|0\.0\.0\.0|host|hostname)$", host, re.I):
                    continue
                if DB_WORD & set(name.upper().split("_")) or re.match(r"(db|pg)?(host(name|addr)?|server(name)?)$", name, re.I) and NEAR_DB.search(around):
                    self.stop(p, text, m.start(), f"sets a database host ({host})")
            for m in STACK.finditer(text):
                if not self.mine.search(self.near(text, m.start(), 10)):
                    self.stop(p, text, m.start(), f"sets up a database without {self.names[0]}")
            for m in re.finditer(r"(?<![\w.])(?:process\.env\.)?([A-Z][A-Z0-9_]+)\b", text):
                if names_place(m.group(1)) and m.group(1) not in self.known | alias:
                    line = text[text.rfind("\n", 0, m.start()) + 1:].split("\n", 1)[0]
                    if not self.mine.search(line):
                        self.stop(p, text, m.start(), f"uses {m.group(1)}, which this check does not set. Add --env {m.group(1)}={{url}} (or {{host}}, {{db}}, {{path}})")
            for m in re.finditer(r"(?:environ(?:\.get)?|getenv|process\.env|ENV(?:\.fetch)?)[\[(.'\"\s]{1,4}([a-z]\w*)", text):
                if names_place(m.group(1)) and m.group(1) not in self.known:
                    self.stop(p, text, m.start(), f"reads {m.group(1)}, which this check does not set. Add --env {m.group(1)}={{url}} (or {{host}}, {{db}}, {{path}})")

    @staticmethod
    def near(text, at, n):
        lines, k = text.splitlines(), text.count("\n", 0, at)
        return "\n".join(lines[max(0, k - n):k + n + 1])

    def stop(self, p, text, at, what):
        line = text.count("\n", 0, at) + 1
        raise CannotCheck(f"{p.relative_to(self.src)}:{line} {what}. Nothing was run. Make sure the command only uses {', '.join(self.names)}, then pass --trust-config")


def project_files(safe, pat):
    for root, dirs, files in os.walk(safe.root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS - {"dist", "build", "target"} and not safe.is_deps(os.path.join(root, d)) and not re.match(r"tests?$|docs?$", d)]
        yield from (Path(root) / f for f in files if re.search(pat, f))


def is_database(path):
    if re.search(r"\.(db3?|sqlite3?|s3db|duckdb)(-wal|-journal)?$", str(path), re.I):
        return True
    if path.suffix.lower() in (".py", ".js", ".ts", ".json", ".md", ".html", ".css", ".png", ".jpg", ".svg", ".txt", ".sql"):
        return False
    with open(str(path), "rb") as f:
        return f.read(16) == b"SQLite format 3\0"


class Project:
    """A copy of the project where the user's migration commands run."""

    def __init__(self, safe, a, engine, box):
        self.safe, self.src, self.dir, self.timeout, self.box, self.heard = safe, Path(safe.root), box / "project", a.timeout, box, []
        self.specs = [s.split("=", 1) if "=" in s else [s, "{url}"] for s in a.env or ["DATABASE_URL={url}"]]
        self.commands = {k: v and safe.rewrite(v, self.dir) for k, v in (("old", a.old_cmd), ("new", a.new_cmd), ("down", a.down_cmd))}
        guard = Guard(safe, engine, self.specs, a.trust_config)
        guard.check(self.commands.values(), self.specs, a.keep_env)
        files = [f for f in safe.survey() if not re.search(r"\.(db|sqlite3?)$", f[1])]
        safe.check_size([(files, 1)])
        safe.copy(self.dir, files)
        safe.given = dict.fromkeys(guard.names, "")  # filled in for each run
        env = safe.env(self.dir)
        # Anything that names a database and is not ours stays behind, whatever --trust-config says.
        self.env = {k: v for k, v in env.items() if k in a.keep_env or not names_place(k) and not (re.search(r"(HOST|SERVER|ENDPOINT)$", k, re.I) and "." in v)
                    and (not re.match(r"\w[\w+]*://", v) or k.lower().endswith("_proxy"))}
        more = set(env) - set(self.env) - set(guard.names)
        safe.dropped.update(dict.fromkeys(more, "login"))
        safe.say("Not passed on, because they may name a live service: ", more)
        self.real = self.stamps()

    def stamps(self):
        """Every database file the project can reach, through its links too."""
        out, seen, todo, count = {}, set(), [self.src], 0
        while todo:
            top = todo.pop()
            for root, dirs, files in os.walk(str(top), followlinks=True):
                real = os.path.realpath(root)
                if real in seen:
                    dirs[:] = []
                    continue
                seen.add(real)
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not self.safe.is_deps(os.path.join(root, d))]
                count += 1 + len(files)
                if count > 200000:
                    raise CannotCheck("the project and its links hold too many files to watch for changes to real databases. Run from a smaller folder with --project")
                for f in files:
                    p = Path(os.path.realpath(os.path.join(root, f)))
                    try:
                        if p.is_file() and is_database(p):
                            st = p.stat()
                            out[p] = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                    except OSError:
                        pass
        return out

    def run(self, cmd, fields):
        env = dict(self.env)
        if "host" in fields:
            env.update(PGHOST=fields["host"], PGPORT=fields["port"], PGUSER=fields["user"], PGDATABASE=fields["db"])
        else:  # a client that falls back to its defaults must find nothing
            env.update(PGHOST=str(self.box), PGPORT="1")
        env.update(MYSQL_UNIX_PORT=str(self.box / "none"), MYSQL_TCP_PORT="1")
        for name, form in self.specs:
            try:
                env[name] = form.format(**fields)
            except (KeyError, IndexError, ValueError):
                raise CannotCheck(f"bad --env {name}={form}; it can use {', '.join('{' + f + '}' for f in fields)}")
        code, out, _ = self.safe.run(cmd, self.dir, env, self.timeout)
        self.heard.append(out)
        now = self.stamps()
        touched = [str(k) for k in sorted({*now, *self.real}) if now.get(k) != self.real.get(k)]
        if touched:
            raise CannotCheck(f"STOP: a real database file changed while '{hide(cmd)}' ran: {', '.join(touched)}. The command may be ignoring {self.specs[0][0]}")
        if code is None:
            raise CannotCheck(f"'{hide(cmd)}' took more than {self.timeout}s")
        if code in (126, 127):
            raise CannotCheck(f"'{hide(cmd)}' could not start: {out.strip()[-300:]}")
        if code:
            return Failure(out)


# ---------- the check ----------

def last_lines(text, n=4):
    keep = [x.strip() for x in text.splitlines() if x.strip()]
    best = [x for x in keep if re.search(r"error|constraint|DETAIL|violat|null", x, re.I)]
    return " | ".join((best or keep)[-n:])[:500]


def parse_assume(items):
    out = set()
    for x in items:
        m = re.match(r"([\w.]+)\.([\w,]+):(notnull|unique|linked|plain)$", x)
        rule = re.match(r"([\w.]+):check:(.+)$", x)
        if rule:
            out.add((rule.group(1).lower(), (rule.group(2),), "check"))
            continue
        if not m:
            raise CannotCheck(f"bad --assume {x}; write it like users.email:notnull (or unique, linked, plain)")
        out.add((m.group(1).lower(), tuple(m.group(2).lower().split(",")), m.group(3)))
    return out


def check(safe, a, box, open_db):
    found, notes = [], []
    if a.base:
        need_ref(a.base, a.migrations if a.migrations and Path(a.migrations).is_dir() else a.repo)
    project, folder = None, None
    if a.migrations:
        folder = Path(a.migrations)
        migs = load_dir(folder)
        new_names, how, edited = choose_new(folder, migs, a.new, a.base)
        old, new = [m for m in migs if m.name not in new_names], [m for m in migs if m.name in new_names]
        engine = a.engine or guess_engine(migs)
        for n in edited:
            found.append(Finding("CHECK", n, f"This migration was edited since {a.base}. Databases that already ran it will not run it again."))
        for m in new:
            later = [o.name for o in old if version(o.name) and version(m.name) and version(o.name) > version(m.name)]
            if later:
                found.append(Finding("CHECK", m.name, f"It sorts before {later[-1]}, which is already applied. Some tools skip it or refuse."))
            twins = [o.name for o in migs if o is not m and version(o.name) and version(o.name) == version(m.name)]
            if twins:
                found.append(Finding("CHECK", m.name, f"It has the same number as {twins[0]}."))
        if not any(m.up for m in new):
            raise CannotCheck(f"{', '.join(new_names)} has no SQL to run")
        stmts = [s for m in new for s in m.up]
        texts = [s.clean for m in migs for s in m.up]
        can_down = all(m.down for m in new)
    else:
        if not (a.old_cmd and a.new_cmd):
            raise CannotCheck("give --migrations DIR, or both --old-cmd and --new-cmd")
        engine, old, new, how = a.engine, [], [], "--new-cmd"
        if not engine:
            raise CannotCheck("with commands, pass --engine sqlite or --engine postgres")
        stmts = [s for f in a.sql_file for s in split(read(Path(f)), Path(f).name)]
        texts, can_down = [s.clean for s in stmts], bool(a.down_cmd)
    sql = Sql(stmts, known=bool(a.migrations))
    if a.migrations:
        for m in new:
            found += half_done(m.up, m.wrapped, m.notx)
    else:
        found += half_done(stmts, False, False)
    lock_list = locks(stmts, sql.fresh) if engine == "postgres" else []
    found += lock_list
    print(f"New: {', '.join(m.name for m in new) if new else hide(a.new_cmd)} ({how}). Applied before it: {str(len(old)) + ' migrations' if a.migrations else hide(a.old_cmd)}.")
    try:
        db = open_db(engine)
    except CannotCheck:
        report(found, a.expect, partial=True)
        raise
    if not a.migrations:
        project = safe.project = Project(safe, a, engine, box)

    def step(handle, which, fk=False):
        if project:
            cmd = project.commands[which]
            was = db.mark(handle)
            err = project.run(cmd, db.fields(handle))
            if not err and which != "old" and db.mark(handle) == was:
                raise CannotCheck(f"'{hide(cmd)}' changed nothing in the throwaway database. It may be using ANOTHER database: check that it reads {project.specs[0][0]}, and look at the database it did reach")
            return err
        for m in {"old": old, "new": new, "down": new[::-1]}[which]:
            err = db.run(handle, m.down if which == "down" else m.up, getattr(m, "notx_down", m.notx) if which == "down" else m.notx, fk)
            if err:
                return err

    start = db.new()
    if a.schema:
        err = db.run(start, split(read(Path(a.schema)), Path(a.schema).name), notx=True)
        if err:
            raise CannotCheck(f"{a.schema} did not load: {last_lines(err.text)}")
    err = step(start, "old")
    if err:
        where = f" at {err.stmt.where()}" if err.stmt else ""
        raise CannotCheck(f"the earlier migrations fail{where}, so the new one was not tried: {last_lines(err.text)}")
    empty = db.read(start)
    if project and not empty.tables:
        raise CannotCheck(f"--old-cmd made no tables in the throwaway database. It may be using ANOTHER database: check that it reads {project.specs[0][0]}, and look at the database it did reach")
    seeded, seed_rows = {}, 0
    if a.seed:
        err = db.run(start, split(read(Path(a.seed)), Path(a.seed).name))
        if err:
            raise CannotCheck(f"the seed file does not load{' at ' + err.stmt.where() if err.stmt else ''}: {last_lines(err.text)}")
        planted = db.read(start)
        seeded = {n: len(t.rows) - len(empty.tables[n].rows) for n, t in planted.tables.items() if n in empty.tables and len(t.rows) > len(empty.tables[n].rows)}
        seed_rows = sum(seeded.values())
        if not seeded:
            raise CannotCheck("the seed file put no rows in any table")
        db.after_seed(start, planted)
        for n in seeded:
            for c, col in empty.tables[n].cols.items():
                vals = [x[c] for x in planted.tables[n].rows]
                if not re.search(r"char|text|clob|string|^$", col.type, re.I):
                    continue
                if mostly(vals, dates):
                    col.looks = "date"
                elif mostly(vals, lambda v: re.fullmatch(r"\s*\W?\s*-?\d[\d,]*(\.\d+)?\s*", v)):
                    col.looks = "number"
                elif re.search("name", c) and mostly(vals, lambda v: re.fullmatch(r"[A-Z][\w'.-]+( [A-Z][\w'.-]+)+", v)):
                    col.looks = "name"

    assumed = parse_assume(a.assume)
    for t, cs, what in assumed:
        if what == "check":
            cs = ()
        if t not in empty.tables or any(c not in empty.tables[t].cols for c in cs):
            raise CannotCheck(f"--assume names {t}.{','.join(cs)}, which does not exist before the migration")
    refs, broken = future_links(empty, stmts), None
    fills = trace_fills(stmts, sql)
    seed_hits = set()
    if seeded:  # the seed alone first: a failure here is about the user's own rows
        alone = db.clone(start)
        err = step(alone, "new")
        if err:
            if re.search(ENV_ERRORS, err.text):
                raise CannotCheck("the migration needs something this throwaway database lacks: " + last_lines(err.text))
            print(f"Database: {db.label}, thrown away afterwards. Data: {plural(seed_rows, 'row')} in {plural(len(seeded), 'table')}, all from the seed. It failed before made-up rows were added.")
            found += untried(fills, planted, engine)
            add_queries(found, Asker(db, start, planted, stmts, fills, refs))
            found.append(Finding("PROBLEM", "migration", f"It fails{' at ' + err.stmt.where() if err.stmt else ''} on your seed data: {last_lines(err.text).rstrip('.')}. Nothing after that point was checked."))
            return finish(found, a, [])
        moved = db.read(alone)
        seen_there, _, maps = compare(planted, moved, sql)
        db.drop(alone)
    for _ in range(12):
        pre = db.clone(start)
        maker = Maker(engine, empty, db, pre, assumed, a.random_seed, texts, a.rows, refs)
        maker.fill()
        before = db.read(pre)
        total = sum(len(t.rows) for t in before.tables.values())
        if empty.tables and not total:
            raise CannotCheck("no table accepted made-up rows; pass --seed. First reason: " + next(iter(maker.empty.values()), "unknown"))
        post = db.clone(pre)
        was = None if project else db.mark(post)
        broken = step(post, "new")
        if not broken:
            if was is not None and db.mark(post) == was:
                raise CannotCheck("the migration changed nothing, neither the schema nor any row, so nothing was checked. If it only touches certain rows, pass some of them with --seed")
            fresh_orphans = db.orphans(post) - db.orphans(pre)
            hit = next(((t, cs, p) for t, cs, p in fresh_orphans), None)
            key = None
            if hit:
                t, cs, target = hit
                had = before.tables.get(t) and any(tuple(f["cols"]) == cs for f in before.tables[t].fks)
                if not had and t in before.tables and len(cs) == 1 and cs[0] in before.tables[t].cols and (t, cs, "linked") not in assumed:
                    key = (t, cs, "linked")
                    refs.setdefault((t, cs[0]), (target, None))
                    found.append(Finding("DATA", f"{t}.{cs[0]}", f"The new foreign key is broken from the start when {t}.{cs[0]} {SAYS['linked']}. SQLite accepts that silently.\nIf your real data has none, rerun with --assume {t}.{cs[0]}:linked"))
                    found[-1].queries = [query(key, before, refs)]
                else:
                    found.append(Finding("PROBLEM", f"{t}.{','.join(cs)}", f"{fresh_orphans[hit]} rows now point at {target} rows that do not exist.", data=True))
                    found[-1].parent = target
            if not key:
                break
        else:
            if re.search(ENV_ERRORS, broken.text):
                raise CannotCheck("the migration needs something this throwaway database lacks: " + last_lines(broken.text))
            key = explain(broken, before, assumed, new_checks(stmts))
            if not key:
                break
            t, cs, what = key
            m = re.search(r'is not present in table "([^"]+)"', broken.text)
            if m and what == "linked":
                refs.setdefault((t, cs[0]), (m.group(1).lower(), None))
            spot, says, rule = f"{t}.{','.join(cs)}", SAYS.get(what), what
            if what == "check":
                spot, says, rule = t, f"has rows that break CHECK ({cs[0]})", f"'check:{cs[0]}'" if "'" not in cs[0] else f'"check:{cs[0]}"'
            found.append(Finding("DATA", spot, f"The migration fails{' at ' + broken.stmt.where() if broken.stmt else ''} when {spot} {says}. The old schema allows that.\nError: {last_lines(broken.text)}"
                                 f"\nIf your real data shows no trouble, rerun with --assume {spot}:{rule}"))
            found[-1].queries = [query(key, before, refs, broken.text)]
        assumed.add(key)
        db.drop(pre)
        db.drop(post)
    where = f" at {broken.stmt.where()}" if broken and broken.stmt else ""
    base_rows = sum(len(t.rows) for t in empty.tables.values())
    made = total - seed_rows - base_rows
    parts = [f"{n} {what}" for n, what in ((seed_rows, "from the seed"), (base_rows, "from the earlier migrations"), (made, "made up")) if n]
    full = plural(sum(1 for t in before.tables.values() if t.rows), "table")
    print(f"Database: {db.label}, thrown away afterwards. Data: {plural(total, 'row')} in {full}, " + (f"all {parts[0].split(' ', 1)[1]}" if len(parts) == 1 else ", ".join(parts) or "none") + ".")
    if broken:
        blank = db.clone(start)
        also = step(blank, "new") if not seeded else None
        found += untried(fills, before, engine)
        asker = Asker(db, pre, before, stmts, fills, refs)
        for n in before.tables:
            got = list(asker.deleted(n))
            if got and n in sql.deletes:
                found.append(Finding("VALUE", n, "The migration also deletes rows here. It stopped, so the result was not seen.", data=True))
                found[-1].queries = got
        add_queries(found, asker)
        half = " It does not run in one transaction, so a failure leaves the database half changed." if a.migrations and not broken.atomic else ""
        found.append(Finding("PROBLEM", "migration", f"It fails{where} " + ("even on empty tables" if also else "on made-up rows, though your seed data passes" if seeded else "as soon as the tables have rows") + f": {last_lines(broken.text).rstrip('.')}.{half} Nothing after that point was checked."))
        return finish(found, a, [])

    after = db.read(post)
    if seeded:
        mark_seed(before.tables, planted, empty)
    asker = Asker(db, pre, before, stmts, fills, refs)
    results, gone, tables = compare(before, after, sql)
    results += conversions(before, after, sql, tables, fills)
    if seeded:
        seed_hits = {f.subject for f in seen_there if f.data and f.level == "PROBLEM"}
    for f in results:
        if f.data and f.subject in seed_hits and f.level == "PROBLEM":
            f.text += "" if f.lost or "seed rows show it" in f.text else "\nYour own seed rows show it too."
        elif f.level == "PROBLEM" and f.from_text and (f.from_text[0], f.from_text[1:], "plain") not in assumed:
            f.level = "DATA"
            f.text += f"\nIf your real data converts cleanly, rerun with --assume {f.subject}:plain"
    found += results
    follow_lost_rows(results, found, before, after, sql, tables, asker)
    rewritten = {f.subject for f in results if "rewrote" in f.text}
    for f in list(found):  # the real run settles whether a type change rewrites the table
        m = re.match(r"A type change can rewrite (\S+) under", f.text)
        if m and f in lock_list and m.group(1) in tables:
            found.remove(f)
    schema_changed = {n for n, t in before.tables.items() if n not in tables or squash(repr([(c.name, c.type) for c in t.cols.values()])) != squash(repr([(c.name, c.type) for c in after.tables[tables[n]].cols.values()]))}
    touched = schema_changed | {n for n in before.tables if any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", s.mask, re.I) for s in stmts)}
    blind = {n: e for n, e in maker.empty.items() if n in touched and not before.tables[n].rows}
    for n, e in maker.empty.items():
        if n not in blind:
            notes.append(f"{n} stayed empty ({e}). The migration does not seem to touch it.")

    linked = any(t.fks for t in list(before.tables.values()) + list(after.tables.values()))
    if linked and engine == "postgres":
        notes.append("Foreign keys: on. PostgreSQL always enforces them.")
    elif linked and not a.migrations:
        notes.append("Foreign keys: whatever your command sets. SQLite leaves them off unless the connection turns them on.")
    elif linked:
        strict = db.clone(pre)
        err = step(strict, "new", fk=True)
        uses = fk_switch(a.repo)
        lead = f"Your code turns foreign keys on ({uses})." if uses else "If your app or migration tool turns foreign keys on:"
        level, count = "PROBLEM" if uses else "CHECK", len(found)
        if err:
            found.append(Finding(level, "foreign keys", f"{lead} The migration fails{' at ' + err.stmt.where() if err.stmt else ''}: {last_lines(err.text)}. With them off, SQLite's default, it runs."))
        else:
            other = db.read(strict)
            for n, t in after.tables.items():
                less = len(t.rows) - len(other.tables[n].rows) if n in other.tables else 0
                emptied = sum(1 for c in t.cols if len(holds(t.rows, c)) > len(holds(other.tables[n].rows, c))) if n in other.tables and not less else 0
                if less > 0 or emptied:
                    drop = any(re.match(r"drop\s+table", s.mask, re.I) for s in stmts)
                    what = f"deletes {less} of {len(t.rows)} rows in {n}" if less else f"clears values in {n}"
                    found.append(Finding(level, n, f"{lead} {'DROP TABLE' if drop else 'DELETE'} on its parent {what}." + (" PRAGMA foreign_keys=OFF does nothing inside a transaction, and most tools open one." if drop else "")))
        for f in found[count:]:
            f.rank = 1
        notes.append("Foreign keys: off in the main run, which is SQLite's default. A second run with them on " + ("gave a different result, listed above." if len(found) > count else "gave the same result."))

    if can_down:
        found += down_and_up(db, step, before, after, post, found, Sql([s for m in new for s in m.down], known=bool(a.migrations)))
    else:
        notes.append("No down step, so going back was not checked. Plan on a backup or a forward fix.")
    found += code_uses(a.repo, a.base, folder, gone)
    if rewritten:
        notes.append("Rewrites were seen in the real run, not guessed from the SQL.")
    if engine == "postgres" and not a.migrations and not stmts:
        notes.append("Locks were not checked. Give the SQL with --sql-file, for example from 'alembic upgrade --sql' or 'manage.py sqlmigrate'.")
    add_queries(found, asker)
    code = finish(found, a, notes, bool(before.tables))
    if blind and code == 0:
        raise CannotCheck("the migration touches tables that stayed empty; pass --seed. " + "; ".join(f"{n}: {e}" for n, e in blind.items()))
    for n, e in blind.items():
        print(f"Not checked: {n} stayed empty ({e}). Pass --seed.")
    return code


def fk_switch(repo):
    pat = re.compile(r"foreign_keys\s*[=(]\s*['\"]?(on|1|true)\b|[?&]_(fk|foreign_keys)=(1|on|true)", re.I)
    for n, text in code_files(repo, None, re.compile(r"\.(md|sql|lock)$|(^|/)(node_modules|tests?)/"), None, "foreign_keys", "_fk"):
        for i, line in enumerate(text.splitlines(), 1):
            if pat.search(line):
                return f"{n}:{i}"


def down_and_up(db, step, before, after, post, found, down_sql):
    out = []
    back = db.clone(post)
    err = step(back, "down")
    if err:
        return [Finding("PROBLEM", "down step", f"It fails{' at ' + err.stmt.where() if err.stmt else ''}: {last_lines(err.text)}")]
    reached = db.read(back)
    known = {f.subject for f in found if f.data}
    said, still = {(f.subject, f.text) for f in found if f.level == "PROBLEM"}, []
    kept = map_tables(after, reached, down_sql)
    for n, t in after.tables.items():
        gone = len(t.rows) - len(reached.tables[kept[n]].rows) if n in kept else 0
        if gone > 0:
            out.append(Finding("PROBLEM", n, f"The down step deletes {gone} of {len(t.rows)} rows that the migration had kept.", data=True))
    for f in compare(before, reached, down_sql, down=True)[0]:
        if f.level == "NOTE" and f.data:
            continue
        if (f.subject, f.text) in said:
            still.append(f"{f.subject}: {f.text}")
            continue
        level = "CHECK" if f.data and (f.subject in known or f.level != "PROBLEM") else "NOTE" if f.level == "NOTE" else f.level
        if "rewrote" not in f.text:
            out.append(Finding(level, f.subject, "After up then down: " + f.text, data=f.data))
    if still:
        out.append(Finding("PROBLEM", "down step", "It does not put these back:" + "".join("\n- " + x for x in still)))
    err = step(back, "new")
    if err:
        out.append(Finding("PROBLEM", "up again", f"The migration fails when run again after its down step: {last_lines(err.text)}"))
        return out
    again = db.read(back)
    for t in list(after.tables.values()) + list(again.tables.values()):
        t.rows = []
        for c in t.cols.values():
            c.seq = None
    for f in compare(after, again, Sql([]), down=True)[0]:
        if f.level == "PROBLEM":
            out.append(Finding("PROBLEM", f.subject, "Up, down, up gives a different schema from up alone: " + f.text.replace("The down step leaves", "The second up has")))
    return out


TITLES = (("LOSS", "PROBLEM: DATA LOST OR WRONG"), ("VALUE", "CHECK THIS: CONVERTED VALUES"), ("PROBLEM", "PROBLEM"),
          ("DATA", "DEPENDS ON YOUR DATA"), ("CHECK", "CHECK THIS"), ("NOTE", "NOTED"))


def plural(n, word):
    return f"{n} {word}{'s' * (n != 1)}"


def report(found, expect, partial=False):
    unique, seen = [], set()
    for f in found:
        if (f.subject, f.text) not in seen:
            seen.add((f.subject, f.text))
            unique.append(f)
    ok = [f for f in unique if any(re.search(e, f"{f.subject}: {f.text}") for e in expect)]
    left = [f for f in unique if f not in ok]
    asked = []
    for level, title in TITLES:
        group = [f for f in left if ("LOSS" if f.level == "PROBLEM" and f.data else f.level) == level]
        group.sort(key=lambda f: (f.rank, "still mentions it" in f.text, not f.data, "After up then down" in f.text))
        if group:
            print(f"\n{title}")
            for f in group:
                print(f"  {f.subject}: " + f.text.replace("\n", "\n      "))
                fresh = [q for q in f.queries if q not in asked]
                asked += fresh
                if f.queries:
                    print(f"      Real data: run {'query' if len(f.queries) == 1 else 'queries'} {', '.join(str(asked.index(q) + 1) for q in f.queries)} below.")
    if asked:
        print("\nRUN THESE ON THE REAL DATABASE (read-only, before the migration)")
        for i, q in enumerate(asked, 1):
            print(f"  -- {i}\n  {' '.join(q.split())}")
    if ok:
        print("\nACCEPTED WITH --expect\n" + "\n".join(f"  {f.subject}: {f.text.splitlines()[0]}" for f in ok))
    for e in expect:
        if not partial and not any(re.search(e, f"{f.subject}: {f.text}") for f in unique):
            print(f"\nwarning: --expect '{e}' matched nothing")
    return Counter(f.level for f in left)


def finish(found, a, notes, had_tables=True):
    n = report(found, a.expect)
    print()
    for x in notes:
        print(x)
    tail = f" {n['CHECK']} to look at by hand." if n["CHECK"] else ""
    if n["PROBLEM"] or n["DATA"] or n["VALUE"]:
        parts = ([f"{n['PROBLEM']} problem{'s' * (n['PROBLEM'] != 1)}"] if n["PROBLEM"] else []) + ([f"{n['DATA']} that depend{'s' * (n['DATA'] == 1)} on your real data"] if n["DATA"] else [])
        if n["VALUE"]:
            parts.append(f"{plural(n['VALUE'], 'set')} of changed values to confirm")
        print(f"Not shown to be safe: {', '.join(parts)}.{tail}")
        return 1
    print(("No problem found on this data." if had_tables else "It runs on an empty database. There was no earlier table to protect.") + tail)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--engine", choices=["sqlite", "postgres"], help="guessed from the SQL when possible")
    ap.add_argument("--migrations", help="folder of .sql migrations (dbmate, goose, sql-migrate, golang-migrate, Flyway, Prisma, Diesel or plain)")
    ap.add_argument("--new", action="append", default=[], help="migration to check; repeatable. Default: uncommitted ones, or the last")
    ap.add_argument("--base", help="git ref that is deployed now: migrations missing there are new, and its code is searched too")
    ap.add_argument("--old-cmd", help="command that brings an empty database to the current state")
    ap.add_argument("--new-cmd", help="command that applies the new migration")
    ap.add_argument("--down-cmd", help="command that reverts it")
    ap.add_argument("--env", action="append", help="NAME=TEMPLATE for the commands, using {url} {path} {db} {host} {port} {user}; repeat. Default DATABASE_URL={url}")
    ap.add_argument("--project", default=".", help="folder to copy and run the commands in")
    ap.add_argument("--trust-config", action="store_true", help="run commands even though the project or environment names another database. Those variables are still not passed on")
    ap.add_argument("--sql-file", action="append", default=[], help="with commands: the SQL they run, for the lock check")
    ap.add_argument("--schema", help=".sql file to load before the old migrations")
    ap.add_argument("--seed", help=".sql file with realistic rows, written for the schema before the new migration")
    ap.add_argument("--rows", type=int, default=100, help="ordinary made-up rows per table; awkward rows are added on top")
    ap.add_argument("--random-seed", type=int, default=1)
    ap.add_argument("--assume", action="append", default=[], metavar="TABLE.COL:RULE", help="fact you checked on real data; RULE is notnull, unique, linked or plain. Also TABLE:check:EXPRESSION")
    ap.add_argument("--expect", action="append", default=[], metavar="REGEX", help="finding that is intended")
    ap.add_argument("--repo", default=".", help="code to search for dropped and renamed names")
    ap.add_argument("--pg-host", help="local PostgreSQL host or socket folder")
    ap.add_argument("--pg-port", type=int)
    ap.add_argument("--pg-user")
    ap.add_argument("--timeout", type=int, default=120, help="seconds for each step")
    Safety.options(ap)
    a = ap.parse_args()
    if a.migrations and (a.old_cmd or a.new_cmd or a.down_cmd):
        ap.error("use --migrations or the commands, not both")
    if a.rows < 1:
        ap.error("--rows must be at least 1")
    for e in a.expect:
        try:
            re.compile(e)
        except re.error as x:
            ap.error(f"--expect is not a valid regex: {x}")
    if not os.path.isdir(a.project):
        ap.error(f"no such folder: {a.project}")
    try:
        safe = Safety(a.project, argparse.Namespace(**{**vars(a), "env": []}), fail=cannot)
        with safe.temp("migcheck-") as box:
            return watched(safe, a, box)
    except CannotCheck as e:
        print(f"\ncould not check: {e}")
        return 2


def watched(safe, a, box):
    opened = []

    def open_db(engine):
        opened.append(Lite(box, a.timeout) if engine == "sqlite" else Pg(safe, box, a.timeout, a.pg_host, a.pg_port, a.pg_user))
        return opened[0]

    safe.at_end(lambda: [d.close() for d in opened])
    safe.project = None
    try:
        code, why = check(safe, a, box, open_db), ""
    except CannotCheck as e:
        code, why = 2, str(e)
        print(f"\ncould not check: {e}")
    if code and safe.project and spoiled_by(safe, why, *safe.project.heard):
        return 2
    return code


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    try:
        sys.exit(main())
    except Exception as e:  # a crash must not look like "problem found"
        if os.environ.get("MIGCHECK_DEBUG"):
            raise
        print(f"\ncould not check: internal error, {type(e).__name__}: {e}")
        sys.exit(2)
