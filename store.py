#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SQLite store for AUTO-BOOK-DOWNLOADER — single source of truth for the
download plan: priority order, per-book format preference, per-format status
and downloaded file paths.

wishlist.txt remains the human inbox/interface: new hand-written lines are
imported into the DB before each run (additive + pref sync), and the DB
exports the current plan back to wishlist.txt after changes. state.json is
retired — migrated into books.db on first init.

Schema:
  books(key PK, title, author, isbn, pref, priority REAL, status, reason,
        attempts INT, added_at, updated_at)
  book_files(key, fmt, status, path, reason, updated_at, PK(key,fmt))
  meta(k PK, v)
"""
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
DB = PROJECT / "books.db"
WISHLIST = PROJECT / "wishlist.txt"
OLD_STATE = PROJECT / "state.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS books(
  key        TEXT PRIMARY KEY,
  title      TEXT NOT NULL,
  author     TEXT DEFAULT '',
  isbn       TEXT DEFAULT '',
  pref       TEXT DEFAULT '',
  lang       TEXT DEFAULT '',
  cover      TEXT DEFAULT '',
  category   TEXT DEFAULT '',
  priority   REAL NOT NULL DEFAULT 0,
  status     TEXT NOT NULL DEFAULT 'pending',
  reason     TEXT DEFAULT '',
  attempts   INTEGER NOT NULL DEFAULT 0,
  added_at   TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS book_files(
  key        TEXT NOT NULL,
  fmt        TEXT NOT NULL,
  status     TEXT NOT NULL DEFAULT 'pending',
  path       TEXT DEFAULT '',
  reason     TEXT DEFAULT '',
  updated_at TEXT,
  PRIMARY KEY(key, fmt)
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS positions(
  file       TEXT PRIMARY KEY,
  cfi        TEXT NOT NULL,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS watch(
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  query    TEXT NOT NULL UNIQUE,
  added_at TEXT
);
CREATE TABLE IF NOT EXISTS watch_seen(
  term    TEXT NOT NULL,
  rid     TEXT NOT NULL,
  seen_at TEXT,
  PRIMARY KEY(term, rid)
);
CREATE TABLE IF NOT EXISTS hosts(
  domain      TEXT PRIMARY KEY,
  status      TEXT DEFAULT '',
  http_status INTEGER,
  ord         INTEGER NOT NULL DEFAULT 0,
  fails       INTEGER NOT NULL DEFAULT 0,
  checked_at  TEXT
);
"""

VALID_PREFS = ("epub", "pdf", "both")


def now():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def normalize(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    s = re.sub(r"[^a-z0-9\u3040-\u30ff\u4e00-\u9fff]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def key_of(title, author):
    return normalize(title) + "|" + normalize(author)


def connect():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(book_files)")}
    if "remote" not in cols:
        con.execute("ALTER TABLE book_files ADD COLUMN remote TEXT")
        con.commit()
    bcols = {r[1] for r in con.execute("PRAGMA table_info(books)")}
    if "lang" not in bcols:
        con.execute("ALTER TABLE books ADD COLUMN lang TEXT DEFAULT ''")
        con.commit()
    if "cover" not in bcols:
        con.execute("ALTER TABLE books ADD COLUMN cover TEXT DEFAULT ''")
        con.commit()
    if "category" not in bcols:
        con.execute("ALTER TABLE books ADD COLUMN category TEXT DEFAULT ''")
        con.commit()
    return con


def init():
    """Open the DB; on first use migrate state.json + wishlist.txt into it."""
    con = connect()
    n = con.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    if n == 0:
        entries = {}
        if OLD_STATE.exists():
            try:
                entries = json.loads(
                    OLD_STATE.read_text(encoding="utf-8")).get("entries", {})
            except Exception:
                entries = {}
        lines = []
        if WISHLIST.exists():
            lines = [l for l in WISHLIST.read_text(encoding="utf-8").splitlines()
                     if l.strip() and not l.strip().startswith("#")]
        for i, raw in enumerate(lines):
            parts = [p.strip() for p in raw.split("|")]
            title = parts[0]
            author = parts[1] if len(parts) > 1 else ""
            isbn = parts[2] if len(parts) > 2 else ""
            pref = parts[3].lower() if len(parts) > 3 else ""
            if pref not in VALID_PREFS:
                pref = ""
            key = key_of(title, author)
            st = entries.get(key, {}) or {}
            status = st.get("status", "pending")
            if status not in ("done", "missed", "failed", "matched"):
                status = "pending"
            con.execute(
                "INSERT OR REPLACE INTO books(key,title,author,isbn,pref,priority,"
                "status,reason,added_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (key, title, author, isbn, pref, float(i + 1), status,
                 st.get("reason", ""), now(), now()))
            for f, v in (st.get("formats") or {}).items():
                v = v or {}
                con.execute(
                    "INSERT OR REPLACE INTO book_files(key,fmt,status,path,reason,"
                    "updated_at) VALUES(?,?,?,?,?,?)",
                    (key, f, v.get("status", "pending"), v.get("file", "") or "",
                     v.get("reason", ""), now()))
        con.commit()
        if OLD_STATE.exists():
            try:
                OLD_STATE.rename(OLD_STATE.with_name("state.json.migrated"))
            except Exception:
                pass
    return con


# ---------------------------------------------------------------- queries

def list_books(con):
    rows = con.execute("SELECT * FROM books ORDER BY priority, rowid").fetchall()
    out = []
    for i, r in enumerate(rows):
        d = dict(r)
        d["order"] = i + 1
        d["files"] = {fr["fmt"]: dict(fr) for fr in con.execute(
            "SELECT * FROM book_files WHERE key=?", (d["key"],)).fetchall()}
        out.append(d)
    return out


def get_book(con, key):
    r = con.execute("SELECT * FROM books WHERE key=?", (key,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["files"] = {fr["fmt"]: dict(fr) for fr in con.execute(
        "SELECT * FROM book_files WHERE key=?", (key,)).fetchall()}
    return d


def get_file(con, key, fmt):
    r = con.execute("SELECT * FROM book_files WHERE key=? AND fmt=?",
                    (key, fmt)).fetchone()
    return dict(r) if r else None


# ---------------------------------------------------------------- mutations

def add_book(con, title, author, isbn, pref, lang=""):
    key = key_of(title, author)
    if con.execute("SELECT 1 FROM books WHERE key=?", (key,)).fetchone():
        return key, False
    mx = con.execute("SELECT COALESCE(MAX(priority),0) FROM books").fetchone()[0]
    con.execute(
        "INSERT INTO books(key,title,author,isbn,pref,lang,priority,status,"
        "added_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (key, title.strip(), author.strip(), isbn.strip(), pref, lang or "",
         float(mx) + 1.0, "pending", now(), now()))
    con.commit()
    return key, True


def remove_book(con, key):
    con.execute("DELETE FROM book_files WHERE key=?", (key,))
    cur = con.execute("DELETE FROM books WHERE key=?", (key,))
    con.commit()
    return cur.rowcount > 0


def set_pref(con, key, pref):
    if pref not in VALID_PREFS + ("",):
        pref = ""
    cur = con.execute("UPDATE books SET pref=?, updated_at=? WHERE key=?",
                      (pref, now(), key))
    con.commit()
    return cur.rowcount > 0


def set_lang(con, key, lang):
    cur = con.execute("UPDATE books SET lang=?, updated_at=? WHERE key=?",
                      (lang or "", now(), key))
    con.commit()
    return cur.rowcount > 0


def get_pos(con, file):
    r = con.execute("SELECT cfi FROM positions WHERE file=?", (file,)).fetchone()
    return r["cfi"] if r else None


def set_pos(con, file, cfi):
    con.execute("INSERT INTO positions(file,cfi,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(file) DO UPDATE SET cfi=excluded.cfi, "
                "updated_at=excluded.updated_at", (file, cfi, now()))
    con.commit()


def set_cover(con, key, url):
    con.execute("UPDATE books SET cover=?, updated_at=? WHERE key=?",
                (url or "", now(), key))
    con.commit()


def set_category(con, key, category):
    con.execute("UPDATE books SET category=?, updated_at=? WHERE key=?",
                (category or "", now(), key))
    con.commit()


def watch_list(con):
    return [r["query"] for r in con.execute("SELECT query FROM watch ORDER BY id")]


def watch_add(con, q):
    con.execute("INSERT OR IGNORE INTO watch(query, added_at) VALUES(?, ?)",
                (q, now()))
    con.commit()


def watch_remove(con, q):
    cur = con.execute("DELETE FROM watch WHERE query=?", (q,))
    con.execute("DELETE FROM watch_seen WHERE term=?", (q,))
    con.commit()
    return cur.rowcount > 0


def watch_is_seen(con, term, rid):
    return con.execute("SELECT 1 FROM watch_seen WHERE term=? AND rid=?",
                       (term, rid)).fetchone() is not None


def watch_mark(con, term, rid):
    con.execute("INSERT OR IGNORE INTO watch_seen(term, rid, seen_at) "
                "VALUES(?,?,?)", (term, rid, now()))
    con.commit()


def hosts_save(con, domain, status, http_status, ord):
    cur = con.execute("SELECT fails FROM hosts WHERE domain=?",
                      (domain,)).fetchone()
    fails = 0 if status == "healthy" else ((cur["fails"] if cur else 0) + 1)
    con.execute(
        "INSERT INTO hosts(domain,status,http_status,ord,fails,checked_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(domain) DO UPDATE SET "
        "status=excluded.status, http_status=excluded.http_status, "
        "ord=excluded.ord, fails=excluded.fails, checked_at=excluded.checked_at",
        (domain, status, http_status, ord, fails, now()))
    con.commit()


def hosts_map(con):
    return [(r["domain"], r["status"])
            for r in con.execute("SELECT domain, status FROM hosts")]


def hosts_list(con):
    return [dict(r) for r in con.execute(
        "SELECT domain, status, http_status, ord, fails, checked_at "
        "FROM hosts ORDER BY ord")]


def hosts_healthy(con):
    return [r["domain"] for r in con.execute(
        "SELECT domain FROM hosts WHERE status='healthy' ORDER BY ord")]


def set_book_status(con, key, status, reason=""):
    con.execute("UPDATE books SET status=?, reason=?, updated_at=? WHERE key=?",
                (status, reason, now(), key))
    con.commit()


def bump_attempts(con, key):
    con.execute("UPDATE books SET attempts=attempts+1 WHERE key=?", (key,))
    con.commit()


def set_file_status(con, key, fmt, status, path="", reason="", remote=None):
    con.execute(
        "INSERT INTO book_files(key,fmt,status,path,reason,remote,updated_at) "
        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(key,fmt) DO UPDATE SET "
        "status=excluded.status, path=excluded.path, reason=excluded.reason, "
        "remote=COALESCE(excluded.remote, book_files.remote), "
        "updated_at=excluded.updated_at",
        (key, fmt, status, path, reason, remote, now()))
    con.commit()


def move_book(con, key, direction):
    rows = con.execute(
        "SELECT key, priority FROM books ORDER BY priority, rowid").fetchall()
    keys = [r["key"] for r in rows]
    if key not in keys:
        return False
    i = keys.index(key)
    j = {"up": i - 1, "down": i + 1, "top": 0,
         "bottom": len(keys) - 1}.get(direction)
    if j is None or j < 0 or j >= len(keys) or j == i:
        return False
    pi, pj = rows[i]["priority"], rows[j]["priority"]
    con.execute("UPDATE books SET priority=? WHERE key=?", (pj, key))
    con.execute("UPDATE books SET priority=? WHERE key=?", (pi, keys[j]))
    con.commit()
    return True


# ---------------------------------------------------------------- inbox/export

def import_inbox(con):
    """Import wishlist.txt lines into the DB (additive; also syncs changed prefs)."""
    added = 0
    if not WISHLIST.exists():
        return 0
    lines = [l for l in WISHLIST.read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.strip().startswith("#")]
    for raw in lines:
        parts = [p.strip() for p in raw.split("|")]
        title = parts[0]
        if not title:
            continue
        author = parts[1] if len(parts) > 1 else ""
        isbn = parts[2] if len(parts) > 2 else ""
        pref = parts[3].lower() if len(parts) > 3 else ""
        if pref not in VALID_PREFS:
            pref = ""
        lang = parts[4].strip() if len(parts) > 4 else ""
        key = key_of(title, author)
        if not con.execute("SELECT 1 FROM books WHERE key=?", (key,)).fetchone():
            add_book(con, title, author, isbn, pref, lang)
            added += 1
        else:
            cur = con.execute("SELECT pref, lang FROM books WHERE key=?",
                              (key,)).fetchone()
            if pref and pref != cur["pref"]:
                con.execute("UPDATE books SET pref=?, updated_at=? WHERE key=?",
                            (pref, now(), key))
            if lang and lang != (cur["lang"] or ""):
                con.execute("UPDATE books SET lang=?, updated_at=? WHERE key=?",
                            (lang, now(), key))
    con.commit()
    return added


def export_txt(con):
    rows = con.execute("SELECT * FROM books ORDER BY priority, rowid").fetchall()
    header = (
        "# AUTO-BOOK-DOWNLOADER wishlist (auto-export from books.db)\n"
        "# Add NEW books by appending lines:  Title | Author | ISBN | format\n"
        "#   (format = epub|pdf|both; blank ISBN slot: T | A | | epub)\n"
        "# Reorder / status / delete live in the DB — manage via the plan page (:8007).\n"
        "#\n"
    )
    lines = []
    for r in rows:
        keys = r.keys()
        lang = (r["lang"] or "") if "lang" in keys else ""
        if r["pref"] or lang:
            line = " | ".join([r["title"], r["author"], r["isbn"],
                               r["pref"] or "", lang]).rstrip(" |")
            lines.append(line.rstrip())
        else:
            p = [r["title"], r["author"], r["isbn"]]
            while p and not p[-1]:
                p.pop()
            lines.append(" | ".join(p))
    WISHLIST.write_text(header + "\n".join(lines) + ("\n" if lines else ""),
                        encoding="utf-8")


# ---------------------------------------------------------------- meta

def get_meta(con, k):
    r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def set_meta(con, k, v):
    con.execute("INSERT INTO meta(k,v) VALUES(?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    con.commit()


def default_settings():
    """Environment-neutral defaults — works out of the box on anyone's machine;
    saved values (UI at /settings) override these in books.db."""
    return {
        "books_dir": str(Path.home() / "Downloads" / "BOOKS"),
        "drive_remote": "gdrive:BOOKS",
        "book_formats": "both",
        "book_drive": "1",
    }


def get_settings(con):
    """Effective settings; second return value = keys explicitly saved via UI."""
    out = default_settings()
    saved = {r["k"]: r["v"] for r in con.execute("SELECT k, v FROM meta")
             if r["k"] in out}
    out.update(saved)
    return out, saved


def set_setting(con, k, v):
    set_meta(con, k, v)
