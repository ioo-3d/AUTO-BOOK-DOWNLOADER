#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Plan server for AUTO-BOOK-DOWNLOADER — the management page:
search Z-Library, add results to the download plan (wishlist), set per-book
format preference and priority (line order), watch live statuses, trigger runs.

Stdlib only. Default port 8007 (override: PLAN_PORT).

Endpoints:
  GET  /                -> management page (Chinese UI)
  GET  /api/search?q=.. -> trimmed zlib search results
  GET  /api/plan        -> plan entries (wishlist + state) + quota + run status
  POST /api/plan/add    -> {title, author, isbn, pref}
  POST /api/plan/move   -> {key, dir: up|down|top|bottom}
  POST /api/plan/pref   -> {key, pref: epub|pdf|both|""}
  POST /api/plan/remove -> {key}
  POST /api/run         -> start download_books.py in the background
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))
import store

LOG = PROJECT / "downloads.log"
ZLIB = os.environ.get("ZLIB_BIN", "/Users/ioo3d-mac/.local/bin/zlib")
PYTHON = os.environ.get("PLAN_PYTHON", "/usr/bin/python3")
PORT = int(os.environ.get("PLAN_PORT", "8007"))
RUN_LOCK = threading.Lock()
RUN = {"proc": None}

# reader: books stream from Google Drive; CACHE_DIR is a disposable read cache
CACHE_DIR = Path(os.environ.get("READ_CACHE", str(PROJECT / ".read-cache")))
BOOK_TYPES = {".epub": "application/epub+zip", ".pdf": "application/pdf",
              ".mobi": "application/x-mobipocket-ebook", ".djvu": "image/vnd.djvu"}


def get_settings():
    """Effective download settings (books.db meta; UI-editable at /settings)."""
    con = open_store()
    try:
        return store.get_settings(con)[0]
    finally:
        con.close()


def rclone_bin():
    b = os.environ.get("RCLONE_BIN", "")
    if b:
        return b
    for cand in (Path.home() / ".local/bin/rclone", Path("/opt/homebrew/bin/rclone"),
                 Path("/usr/local/bin/rclone")):
        if cand.exists():
            return str(cand)
    return "rclone"


def zlib_bin():
    b = os.environ.get("ZLIB_BIN", "")
    if b:
        return b
    for cand in (Path.home() / ".local/bin/zlib", Path("/opt/homebrew/bin/zlib"),
                 Path("/usr/local/bin/zlib")):
        if cand.exists():
            return str(cand)
    return "zlib"


def fetch_book(name):
    """Resolve a book file: read-cache -> local library -> Drive (copyto)."""
    s = get_settings()
    p = CACHE_DIR / name.replace("/", "_")
    if p.exists():
        return p
    loc = Path(s["books_dir"]) / name
    if loc.exists():
        return loc
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([rclone_bin(), "copyto", f"{s['drive_remote']}/{name}", str(p)],
                       capture_output=True, text=True, timeout=300)
    return p if (r.returncode == 0 and p.exists()) else None


def run_zlib(args, timeout=40):
    env = {**os.environ, "ZLIB_BIN": ZLIB,
           "PATH": os.environ.get("PATH", "") + ":/Users/ioo3d-mac/.local/bin"}
    p = subprocess.run([ZLIB] + args, capture_output=True, text=True,
                       env=env, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


# The plan lives in books.db (store.py). wishlist.txt is the inbox/export:
# new hand-written lines are imported on every open_store(); the DB exports
# the current plan back to wishlist.txt after every mutation.

def open_store():
    con = store.init()
    store.import_inbox(con)
    return con


# ---------------------------------------------------------------- payloads

def search_payload(q, count=10, lang=""):
    args = ["search", q, "--json", "--count", str(count)]
    if lang:
        args += ["--language", lang]
    rc, o, err = run_zlib(args)
    if rc != 0:
        return {"error": err.strip()[:200] or f"rc={rc}", "results": []}
    try:
        data = json.loads(o)
    except Exception as e:
        return {"error": str(e), "results": []}
    items = data if isinstance(data, list) else \
        data.get("results", data.get("books", []))
    out = []
    for it in items:
        out.append({
            "id": it.get("id"), "name": it.get("name"),
            "authors": ", ".join(it.get("authors") or []),
            "year": it.get("year"), "publisher": it.get("publisher"),
            "extension": it.get("extension"), "size": it.get("size"),
            "isbn": it.get("isbn_13") or it.get("isbn") or "",
            "cover": it.get("cover"), "language": it.get("language"),
        })
    return {"results": out}


def plan_payload():
    con = open_store()
    out = []
    for i, e in enumerate(store.list_books(con)):
        out.append({
            "key": e["key"], "title": e["title"], "author": e["author"],
            "isbn": e["isbn"], "pref": e["pref"], "order": i + 1,
            "lang": e.get("lang", ""),
            "status": e["status"], "reason": e["reason"],
            "files": {f: fr.get("path") for f, fr in e["files"].items()
                      if fr.get("status") == "done"},
            "remote": {f: fr.get("remote") for f, fr in e["files"].items()
                       if fr.get("status") == "done" and fr.get("remote")},
            "fmt_status": {f: fr.get("status") for f, fr in e["files"].items()},
        })
    quota = None
    try:
        rc, o, err = run_zlib(["profile", "--json"], timeout=15)
        if rc == 0:
            quota = json.loads(o)
    except Exception:
        pass
    return {"entries": out, "quota": quota}


def plan_add(title, author, isbn, pref, lang=""):
    title = (title or "").strip()
    if not title:
        return {"error": "title required"}
    if (pref or "").lower() not in ("epub", "pdf", "both"):
        pref = ""
    con = open_store()
    key, created = store.add_book(con, title, (author or "").strip(),
                                  (isbn or "").strip(), pref, (lang or "").strip())
    store.export_txt(con)
    return {"ok": True, "note": None if created else "already in plan",
            "entry": {"key": key, "title": title,
                      "author": (author or "").strip(),
                      "isbn": (isbn or "").strip(), "pref": pref,
                      "lang": (lang or "").strip()}}


def plan_lang(key, lang):
    con = open_store()
    ok = store.set_lang(con, key, lang)
    store.export_txt(con)
    return {"ok": True} if ok else {"error": "not found"}


def settings_save(body):
    con = open_store()
    s = store.get_settings(con)[0]
    bd = (body.get("books_dir") or "").strip() or s["books_dir"]
    dr = (body.get("drive_remote") or "").strip() or s["drive_remote"]
    bf = (body.get("book_formats") or "").strip()
    if bf not in ("epub", "pdf", "both"):
        bf = s["book_formats"]
    bdv = "1" if body.get("book_drive") == "1" else "0"
    try:
        Path(bd).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return {"error": f"books_dir: {e}"}
    for k, v in (("books_dir", bd), ("drive_remote", dr),
                 ("book_formats", bf), ("book_drive", bdv)):
        store.set_setting(con, k, v)
    return {"ok": True, "settings": store.get_settings(con)[0]}


def rclone_run(args, timeout=90):
    p = subprocess.run([rclone_bin()] + args, capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout


def drive_browse(path="gdrive:"):
    """List one Drive directory: subfolders + file count (for the folder picker)."""
    path = (path or "").strip() or "gdrive:"
    if not path.startswith("gdrive:"):
        path = "gdrive:/" + path.strip("/")
    if not path.endswith(":"):
        path = path.rstrip("/")
    rc, out = rclone_run(["lsjson", path, "--max-depth", "1"])
    if rc != 0:
        return {"error": out.strip()[:160] or f"rc={rc}", "path": path,
                "parent": None, "folders": [], "files": 0}
    try:
        items = json.loads(out)
    except Exception as e:
        return {"error": str(e), "path": path, "parent": None,
                "folders": [], "files": 0}
    folders, files = [], 0
    for it in items:
        if it.get("IsDir"):
            name = it.get("Name", "")
            child = (path + name) if path.endswith(":") else (path + "/" + name)
            folders.append({"name": name, "path": child})
        else:
            files += 1
    parent = None
    if path != "gdrive:" and ":" in path:
        head, _, tail = path.rpartition("/")
        parent = head if (head and tail) else "gdrive:"
    folders.sort(key=lambda f: f["name"].lower())
    return {"path": path, "parent": parent, "folders": folders, "files": files}


def drive_about():
    rc, out = rclone_run(["about", "gdrive:"], timeout=60)
    if rc != 0:
        return {"error": out.strip()[:160] or f"rc={rc}"}
    info = {}
    for line in out.splitlines():
        k, sep, v = line.partition(":")
        if sep and k.strip().lower() in ("total", "used", "free"):
            info[k.strip().lower()] = v.strip()
    return {"total": info.get("total", "?"), "used": info.get("used", "?"),
            "free": info.get("free", "?")}


def env_status():
    """Environment self-check for the settings page (what's configured/missing)."""
    def probe(cmd):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if p.returncode == 0:
                return (p.stdout.strip().splitlines() or ["?"])[0][:80]
        except Exception:
            pass
        return None
    s = get_settings()
    bd = Path(s["books_dir"])
    out = {
        "zlib": {"path": zlib_bin(), "version": probe([zlib_bin(), "version"])},
        "rclone": {"path": rclone_bin(), "version": probe([rclone_bin(), "version"])},
        "books_dir": {"path": str(bd),
                      "writable": os.access(bd, os.W_OK) if bd.exists()
                      else bd.parent.exists()},
        "drive": {"ok": False},
        "drive_remote": {"path": s["drive_remote"], "ok": False},
    }
    try:
        out["drive"]["ok"] = rclone_run(["about", "gdrive:"], timeout=30)[0] == 0
    except Exception:
        pass
    try:
        rc, o = rclone_run(["lsjson", s["drive_remote"], "--max-depth", "1"], timeout=30)
        if rc == 0:
            out["drive_remote"] = {"path": s["drive_remote"], "ok": True,
                                   "files": len(json.loads(o))}
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- accounts

ACCOUNTS_FILE = PROJECT / "accounts.txt"
ZLIB_DOMAIN = os.environ.get("ZLIB_DOMAIN", "https://z-lib.gd")


def load_accounts_file():
    accs = []
    if ACCOUNTS_FILE.exists():
        for raw in ACCOUNTS_FILE.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 2 and parts[0] and parts[1]:
                accs.append({"email": parts[0], "password": parts[1]})
    return accs


def save_accounts_file(accs):
    lines = ["# Z-Library accounts (one per line: email | password)"]
    lines += [f"{a['email']} | {a['password']}" for a in accs]
    ACCOUNTS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def accounts_list():
    accs = load_accounts_file()
    con = open_store()
    try:
        cur = store.get_meta(con, "account_email") or ""
        try:
            idx = int(store.get_meta(con, "account_index") or 0)
        except Exception:
            idx = 0
        out = []
        for a in accs:
            q = None
            raw = store.get_meta(con, "acct_quota:" + a["email"])
            if raw:
                try:
                    q = json.loads(raw)
                except Exception:
                    q = None
            out.append({"email": a["email"], "active": a["email"] == cur,
                        "quota": q})
        pref = accs[idx % len(accs)]["email"] if accs else None
        return {"accounts": out, "current": cur, "preferred": pref}
    finally:
        con.close()


def accounts_add(email, password):
    email = (email or "").strip()
    password = (password or "").strip()
    if not email or not password:
        return {"error": "email + password required"}
    accs = [a for a in load_accounts_file()
            if a["email"].lower() != email.lower()]
    accs.append({"email": email, "password": password})
    save_accounts_file(accs)
    return {"ok": True, **accounts_list()}


def accounts_remove(email):
    email = (email or "").strip()
    accs = load_accounts_file()
    keep = [a for a in accs if a["email"] != email]
    if len(keep) == len(accs):
        return {"error": "not found"}
    save_accounts_file(keep)
    return {"ok": True, **accounts_list()}


def accounts_active(email):
    """Set the preferred account: the downloader's rotation starts here."""
    email = (email or "").strip()
    accs = load_accounts_file()
    con = open_store()
    try:
        for i, a in enumerate(accs):
            if a["email"] == email:
                store.set_meta(con, "account_index", str(i))
                store.set_meta(con, "account_email", email)
                return {"ok": True, **accounts_list()}
        return {"error": "not found"}
    finally:
        con.close()


def accounts_refresh():
    """Log into each account, fetch + cache its profile quota, then restore
    the preferred session."""
    accs = load_accounts_file()
    con = open_store()
    results = []
    try:
        for a in accs:
            q, err = None, None
            rc, o, e = run_zlib(["login", "--domain", ZLIB_DOMAIN,
                                 "--email", a["email"],
                                 "--password", a["password"]], timeout=45)
            if rc == 0:
                rc2, o2, _ = run_zlib(["profile", "--json"], timeout=20)
                if rc2 == 0:
                    try:
                        prof = json.loads(o2)
                        q = {k: prof[k] for k in
                             ("daily_allowed", "daily_amount",
                              "daily_remaining", "premium", "username", "id")
                             if k in prof}
                        store.set_meta(con, "acct_quota:" + a["email"],
                                       json.dumps(q, ensure_ascii=False))
                    except Exception:
                        q = None
            else:
                err = (e or "").strip()[:120] or f"rc={rc}"
            results.append({"email": a["email"], "quota": q, "error": err})
        # restore the preferred session
        try:
            idx = int(store.get_meta(con, "account_index") or 0)
        except Exception:
            idx = 0
        if accs:
            a = accs[idx % len(accs)]
            run_zlib(["login", "--domain", ZLIB_DOMAIN, "--email", a["email"],
                      "--password", a["password"]], timeout=45)
            store.set_meta(con, "account_email", a["email"])
        return {"ok": True, "results": results, **accounts_list()}
    finally:
        con.close()


# ---------------------------------------------------------------- library + positions

def library_payload():
    """Books that have at least one finished file — feeds the cover wall."""
    con = open_store()
    try:
        out = []
        for b in con.execute("SELECT * FROM books ORDER BY priority").fetchall():
            files = con.execute(
                "SELECT fmt, path, remote FROM book_files "
                "WHERE key=? AND status='done' ORDER BY fmt", (b["key"],)).fetchall()
            if not files:
                continue
            keys = b.keys()
            out.append({
                "key": b["key"],
                "title": b["title"], "author": b["author"],
                "lang": (b["lang"] if "lang" in keys else "") or "",
                "cover": (b["cover"] if "cover" in keys else "") or "",
                "category": (b["category"] if "category" in keys else "") or "",
                "files": [{"fmt": f["fmt"],
                           "name": (f["path"] or "").split("/")[-1],
                           "remote": f["remote"] or ""} for f in files],
            })
        return {"books": out}
    finally:
        con.close()


def cat_set(key, category):
    con = open_store()
    try:
        store.set_category(con, (key or "").strip(), category or "")
        return {"ok": True, "books": library_payload()["books"]}
    finally:
        con.close()


# ---------------------------------------------------------------- db management

def _db_table_ok(con, t):
    return any(r[0] == t for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"))


def db_tables():
    con = open_store()
    try:
        out = []
        for n in (r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name")):
            info = list(con.execute(f"PRAGMA table_info({n})"))
            cnt = con.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0]
            out.append({"name": n, "count": cnt,
                        "pks": [c[1] for c in info if c[5]]})
        return {"tables": out}
    finally:
        con.close()


def db_rows(table, offset=0, limit=50):
    con = open_store()
    try:
        if not _db_table_ok(con, table):
            return {"error": f"no table {table}", "cols": [], "rows": [],
                    "total": 0, "pks": []}
        info = list(con.execute(f"PRAGMA table_info({table})"))
        cols = [c[1] for c in info]
        total = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        rows = [dict(r) for r in con.execute(
            f"SELECT * FROM {table} LIMIT ? OFFSET ?", (limit, offset))]
        return {"cols": cols, "rows": rows, "total": total,
                "pks": [c[1] for c in info if c[5]]}
    finally:
        con.close()


def db_cell(table, pk, col, value):
    con = open_store()
    try:
        if not _db_table_ok(con, table) or col not in [
                c[1] for c in con.execute(f"PRAGMA table_info({table})")]:
            return {"error": "bad table/col"}
        w = " AND ".join(f"{k}=?" for k in pk)
        cur = con.execute(f"UPDATE {table} SET {col}=? WHERE {w}",
                          [value] + list(pk.values()))
        con.commit()
        return {"ok": cur.rowcount > 0}
    finally:
        con.close()


def db_rowdel(table, pk):
    con = open_store()
    try:
        if not _db_table_ok(con, table):
            return {"error": "bad table"}
        w = " AND ".join(f"{k}=?" for k in pk)
        cur = con.execute(f"DELETE FROM {table} WHERE {w}", list(pk.values()))
        con.commit()
        return {"ok": cur.rowcount > 0}
    finally:
        con.close()


def db_rowadd(table, values):
    con = open_store()
    try:
        if not _db_table_ok(con, table):
            return {"error": "bad table"}
        cols = [c[1] for c in con.execute(f"PRAGMA table_info({table})")]
        use = {k: v for k, v in (values or {}).items() if k in cols}
        if not use:
            return {"error": "no values"}
        names = ", ".join(use)
        qs = ", ".join("?" for _ in use)
        con.execute(f"INSERT INTO {table}({names}) VALUES({qs})",
                    list(use.values()))
        con.commit()
        return {"ok": True}
    finally:
        con.close()


def db_sql(sql):
    con = open_store()
    try:
        cur = con.execute(sql or "")
        if cur.description:
            cols = [d[0] for d in cur.description]
            rows = [dict(r) for r in cur.fetchall()]
            con.commit()
            return {"cols": cols, "rows": rows}
        con.commit()
        return {"affected": cur.rowcount}
    except Exception as e:
        return {"error": str(e)[:200]}
    finally:
        con.close()


def pos_get(file):
    con = open_store()
    try:
        return {"cfi": store.get_pos(con, file)}
    finally:
        con.close()


def pos_set(file, cfi):
    con = open_store()
    try:
        if file and cfi:
            store.set_pos(con, file, cfi)
        return {"ok": True}
    finally:
        con.close()


# ---------------------------------------------------------------- watch search

def watch_terms():
    con = open_store()
    try:
        return {"terms": store.watch_list(con)}
    finally:
        con.close()


def watch_add(q):
    q = (q or "").strip()
    if not q:
        return {"error": "query required"}
    con = open_store()
    try:
        store.watch_add(con, q)
        return {"ok": True, "terms": store.watch_list(con)}
    finally:
        con.close()


def watch_remove(q):
    con = open_store()
    try:
        ok = store.watch_remove(con, (q or "").strip())
        return ({"ok": True, "terms": store.watch_list(con)} if ok
                else {"error": "not found"})
    finally:
        con.close()


def watch_run():
    p = subprocess.run([sys.executable or "python3",
                        str(PROJECT / "download_books.py"), "--watch-only"],
                       capture_output=True, text=True, timeout=300)
    lines = [l.strip() for l in p.stdout.splitlines() if l.strip()]
    return {"ok": p.returncode == 0, "lines": lines,
            "error": (p.stderr or "").strip()[:200] if p.returncode else None}


# ---------------------------------------------------------------- hosts (zlib domains)

def current_host():
    try:
        p = Path.home() / ".config/zlib/session.json"
        return json.loads(p.read_text(encoding="utf-8")).get("domain", "")
    except Exception:
        return ""


def hosts_payload():
    con = open_store()
    try:
        return {"hosts": store.hosts_list(con), "current": current_host()}
    finally:
        con.close()


def hosts_check():
    p = subprocess.run([sys.executable or "python3",
                        str(PROJECT / "download_books.py"), "--hosts-only"],
                       capture_output=True, text=True, timeout=120)
    lines = [l.strip() for l in p.stdout.splitlines() if l.strip()]
    con = open_store()
    try:
        hosts = store.hosts_list(con)
    finally:
        con.close()
    return {"ok": p.returncode == 0, "lines": lines, "hosts": hosts,
            "current": current_host(),
            "error": (p.stderr or "").strip()[:200] if p.returncode else None}


def plan_move(key, direction):
    con = open_store()
    ok = store.move_book(con, key, direction)
    store.export_txt(con)
    return {"ok": True} if ok else {"error": "not found / no move"}


def plan_pref(key, pref):
    con = open_store()
    ok = store.set_pref(con, key, pref)
    store.export_txt(con)
    return {"ok": True} if ok else {"error": "not found"}


def plan_remove(key):
    con = open_store()
    ok = store.remove_book(con, key)
    store.export_txt(con)
    return {"ok": True} if ok else {"error": "not found"}


def start_run():
    with RUN_LOCK:
        if RUN["proc"] and RUN["proc"].poll() is None:
            return {"ok": True, "note": "already running"}
        env = {**os.environ, "ZLIB_BIN": ZLIB}
        RUN["proc"] = subprocess.Popen(
            [PYTHON, str(PROJECT / "download_books.py")],
            cwd=str(PROJECT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        return {"ok": True}


def run_status():
    running = bool(RUN["proc"] and RUN["proc"].poll() is None)
    tail = ""
    try:
        tail = "\n".join(LOG.read_text(encoding="utf-8").splitlines()[-12:])
    except Exception:
        pass
    return {"running": running, "tail": tail}


# ---------------------------------------------------------------- page

PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>计划下载 · AUTO-BOOK-DOWNLOADER</title>
<script>(function(){try{var v=JSON.parse(localStorage.getItem("zlibthemeVars")||"null");if(v){var r=document.documentElement.style;for(var k in v){if(k!=="__mode")r.setProperty("--"+k,v[k]);}if(v.__mode)r.colorScheme=v.__mode;}}catch(e){}})();</script>
<style>
:root{--bg:#10141c;--card:#1a2130;--line:#2a3448;--tx:#e8edf5;--mut:#8b98ad;
--acc:#4da3ff;--ok:#3ecf8e;--warn:#f5a623;--bad:#ff6b6b;--pend:#6b7688;--input:#0c1017}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"PingFang SC","Hiragino Sans GB",sans-serif;
background:var(--bg);color:var(--tx)}
header{position:sticky;top:0;background:var(--card);border-bottom:1px solid var(--line);
padding:10px 16px;display:flex;gap:10px;align-items:center;z-index:5;flex-wrap:wrap}
h1{font-size:16px;margin:0}
button{background:var(--acc);border:0;color:#fff;border-radius:8px;padding:6px 12px;
cursor:pointer;font-size:13px}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--mut)}
button:disabled{opacity:.5;cursor:default}
input,select{background:var(--input);border:1px solid var(--line);color:var(--tx);
border-radius:8px;padding:6px 8px;font-size:13px}
main{display:grid;grid-template-columns:1fr 1fr;gap:16px;padding:16px;
max-width:1200px;margin:0 auto}
@media(max-width:900px){main{grid-template-columns:1fr}}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px}
h2{font-size:14px;margin:0 0 10px;color:var(--mut)}
.res{display:flex;gap:10px;padding:8px 0;border-bottom:1px solid var(--line);
align-items:center}
.res img{width:42px;height:60px;object-fit:cover;border-radius:4px;background:var(--input)}
.res .t{flex:1;min-width:0}
.res .t b{display:block;font-size:13px}
.res .t span{font-size:11px;color:var(--mut)}
.badge{font-size:11px;border-radius:6px;padding:2px 7px;color:#fff}
.b-epub{background:#2e7d5b}.b-pdf{background:#8a4baf}.b-mobi{background:#b07a2e}
.pl{display:flex;gap:8px;padding:8px 0;border-bottom:1px solid var(--line);
align-items:center;flex-wrap:wrap}
.pl .t{flex:1;min-width:140px}
.pl .t b{font-size:13px;display:block}
.pl .t span{font-size:11px;color:var(--mut)}
.st{font-size:11px;border-radius:6px;padding:2px 7px;white-space:nowrap}
.s-done{background:rgba(62,207,142,.15);color:var(--ok)}
.s-pending{background:rgba(107,118,136,.18);color:var(--pend)}
.s-missed{background:rgba(245,166,35,.15);color:var(--warn)}
.s-failed{background:rgba(255,107,107,.15);color:var(--bad)}
.s-matched{background:color-mix(in srgb, var(--acc) 15%, transparent);color:var(--acc)}
.mini{padding:3px 8px;font-size:12px}
#log{white-space:pre-wrap;font-size:11px;color:var(--mut);background:var(--input);
border-radius:8px;padding:8px;max-height:180px;overflow:auto;margin-top:10px}
.quota{font-size:12px;color:var(--mut);margin-left:auto}
.hint{color:var(--mut);font-size:12px}
</style></head><body>
<header>
 <h1 id="h1">📚 计划下载</h1>
 <span class="quota" id="quota"></span>
 <a href="/db" class="ghost" title="DB 管理 / Database"
   style="text-decoration:none;color:var(--mut);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:13px">🗄</a>
 <a href="/library" class="ghost" title="书库 / Library"
   style="text-decoration:none;color:var(--mut);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:13px">📖</a>
 <a href="/settings" class="ghost" title="设置 / Settings"
   style="text-decoration:none;color:var(--mut);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:13px">⚙</a>
 <button id="langbtn" class="ghost" onclick="toggleLang()">EN</button>
 <button id="runbtn" onclick="runNow()">▶ 立即运行下载</button>
</header>
<main>
 <section>
  <h2 id="searchH">搜索 Z-Library</h2>
  <div style="display:flex;gap:8px;margin-bottom:10px">
   <input id="q" style="flex:1" placeholder="书名 / 作者 / ISBN"
    onkeydown="if(event.key==='Enter')doSearch()">
   <select id="qlang">
    <option value="">任意</option>
    <option>English</option><option>Chinese</option><option>Japanese</option>
    <option>Spanish</option><option>French</option><option>German</option>
    <option>Russian</option><option>Italian</option><option>Portuguese</option>
    <option>Korean</option>
   </select>
   <button id="searchBtn" onclick="doSearch()">搜索</button>
  </div>
  <div id="results"><span class="hint">输入书名开始搜索…</span></div>
 </section>
 <section>
  <h2 id="planH2">下载计划（越靠上优先级越高）</h2>
  <div id="plan"><span class="hint">…</span></div>
  <div id="runstat" style="font-size:12px;color:var(--mut);margin-top:8px"></div>
  <div id="log" style="display:none"></div>
 </section>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>(s==null?"":String(s)).replace(/[&<>"]/g,
  c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const LANGS=["English","Chinese","Japanese","Spanish","French","German","Russian","Italian","Portuguese","Korean"];
const I18N={
 zh:{planH:"📚 计划下载",run:"▶ 立即运行下载",searchH:"搜索 Z-Library",searchBtn:"搜索",searchPh:"书名 / 作者 / ISBN",planH2:"下载计划（越靠上优先级越高）",hint:"输入书名开始搜索…",searching:"搜索中…",noRes:"没有结果",add:"＋计划",planEmpty:"计划为空 — 左边搜索后点「＋计划」",quota:"今日配额 {a}/{b}（剩 {c}）",running:"⏳ 正在下载…",read:"阅读",def:"默认",st_done:"已完成",st_pending:"待下载",st_missed:"未找到",st_failed:"失败",st_matched:"匹配中",lang:"EN",addErr:"添加失败",langAny:"任意语言"},
 en:{planH:"📚 Download Plan",run:"▶ Run now",searchH:"Search Z-Library",searchBtn:"Search",searchPh:"Title / Author / ISBN",planH2:"Download plan (top = higher priority)",hint:"Type a title to search…",searching:"Searching…",noRes:"No results",add:"＋Plan",planEmpty:"Plan is empty — search, then click ＋ on the left",quota:"Today {a}/{b} ({c} left)",running:"⏳ Downloading…",read:"Read",def:"Default",st_done:"Done",st_pending:"Pending",st_missed:"Not found",st_failed:"Failed",st_matched:"Matched",lang:"中文",addErr:"Add failed",langAny:"Any language"}
};
let LANG=localStorage.getItem("zliblang")==="en"?"en":"zh";
const t=k=>(I18N[LANG][k]!==undefined?I18N[LANG][k]:I18N.zh[k]);
function applyStatic(){
  $("h1").textContent=t("planH");
  $("runbtn").textContent=t("run");
  $("searchH").textContent=t("searchH");
  $("searchBtn").textContent=t("searchBtn");
  $("q").placeholder=t("searchPh");
  $("planH2").textContent=t("planH2");
  $("langbtn").textContent=t("lang");
  if($("qlang")&&$("qlang").options.length)$("qlang").options[0].text=t("langAny");
  document.title=t("planH").replace("📚 ","")+" · AUTO-BOOK-DOWNLOADER";
  if(!$("results").dataset.filled)$("results").innerHTML='<span class="hint">'+esc(t("hint"))+'</span>';
  if(window.rebuildThemes)window.rebuildThemes();
}
function toggleLang(){LANG=LANG==="zh"?"en":"zh";localStorage.setItem("zliblang",LANG);applyStatic();loadPlan();if(__res.length)renderResults(__res);}
async function api(path,body){
  const opt=body?{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify(body)}:{};
  const r=await fetch(path,opt);return r.json();
}
let __res=[];
async function doSearch(){
  const q=$("q").value.trim();if(!q)return;
  $("results").innerHTML='<span class="hint">'+esc(t("searching"))+'</span>';
  const d=await api("/api/search?q="+encodeURIComponent(q)+"&lang="+encodeURIComponent(($("qlang")||{}).value||""));
  if(d.error){$("results").innerHTML='<span style="color:var(--bad);font-size:12px">'+esc(d.error)+"</span>";return}
  if(!d.results.length){$("results").innerHTML='<span class="hint">'+esc(t("noRes"))+'</span>';return}
  __res=d.results;renderResults(d.results);
}
function renderResults(results){
  $("results").dataset.filled="1";
  $("results").innerHTML=results.map((r,i)=>`
   <div class="res">
    ${r.cover?`<img src="${esc(r.cover)}" loading="lazy" onerror="this.style.visibility='hidden'">`:'<div style="width:42px;height:60px;background:var(--input);border-radius:4px;flex:none"></div>'}
    <div class="t"><b>${esc(r.name)}</b>
     <span>${esc(r.authors)} · ${esc(r.year||"")} · ${esc(r.publisher||"")}</span>
     <span>${r.extension?`<span class="badge b-${esc(r.extension)}">${esc(r.extension)}</span>`:""} ${esc(r.size||"")} ${esc(r.language||"")}</span></div>
    <select id="pref${i}"><option value="both">both</option><option value="epub">epub</option><option value="pdf">pdf</option></select>
    <button class="mini" onclick="addPlan(${i})">${esc(t("add"))}</button>
   </div>`).join("");
}
async function addPlan(i){
  const r=__res[i];if(!r)return;
  const pref=$("pref"+i)?$("pref"+i).value:"both";
  const au=(r.authors||"").split(",")[0].trim();
  const d=await api("/api/plan/add",{title:r.name,author:au,isbn:r.isbn||"",pref,lang:r.language||""});
  if(d.ok){loadPlan();}else{alert(d.error||t("addErr"));}
}
async function loadPlan(){
  const d=await api("/api/plan");
  const ST={done:[t("st_done"),"s-done"],pending:[t("st_pending"),"s-pending"],
    missed:[t("st_missed"),"s-missed"],failed:[t("st_failed"),"s-failed"],
    matched:[t("st_matched"),"s-matched"]};
  if(d.quota)$("quota").textContent=t("quota")
    .replace("{a}",d.quota.daily_amount).replace("{b}",d.quota.daily_allowed)
    .replace("{c}",d.quota.daily_remaining);
  $("plan").innerHTML=(d.entries||[]).map(e=>{
    const [label,cls]=ST[e.status]||[e.status,"s-pending"];
    const rem=e.remote||{};
    const filesHtml=Object.entries(e.files||{}).map(([f,p])=>{
      const nm=(p||"").split("/").pop();
      const rd=`<a href="/reader?file=${encodeURIComponent(nm)}" style="color:var(--ok)">${esc(t("read"))}</a>`;
      return rem[f]?`<a href="${esc(rem[f])}" target="_blank" style="color:var(--acc)">📄 ${esc(nm)} ↗</a> · ${rd}`:`📄 ${esc(nm)} · ${rd}`;
    }).join(" · ");
    return `<div class="pl">
    <span style="color:var(--mut);font-size:11px;width:20px;flex:none">${e.order}</span>
    <div class="t"><b>${esc(e.title)}</b>
     <span>${esc(e.author)}${e.isbn?" · "+esc(e.isbn):""}${filesHtml?" · "+filesHtml:""}${e.reason?" · "+esc(e.reason):""}</span></div>
    <span class="st ${cls}">${label}</span>
    <select class="mini" onchange="setPref('${esc(e.key)}',this.value)">
     <option value="both"${e.pref==="both"?" selected":""}>both</option>
     <option value="epub"${e.pref==="epub"?" selected":""}>epub</option>
     <option value="pdf"${e.pref==="pdf"?" selected":""}>pdf</option>
     <option value=""${!e.pref?" selected":""}>${esc(t("def"))}</option>
    </select>
    <select class="mini" onchange="setLang('${esc(e.key)}',this.value)">
     <option value=""${!e.lang?" selected":""}>${esc(t("langAny"))}</option>
     ${LANGS.map(l=>`<option${e.lang===l?" selected":""}>${l}</option>`).join("")}
    </select>
    <button class="ghost mini" onclick="mv('${esc(e.key)}','up')">↑</button>
    <button class="ghost mini" onclick="mv('${esc(e.key)}','down')">↓</button>
    <button class="ghost mini" onclick="rmv('${esc(e.key)}')">✕</button>
   </div>`;}).join("")
   ||'<span class="hint">'+esc(t("planEmpty"))+'</span>';
  const r=d.run||{};
  $("runstat").textContent=r.running?t("running"):"";
  $("runbtn").disabled=!!r.running;
  if(r.tail){$("log").style.display="block";$("log").textContent=r.tail;}
}
async function mv(k,dir){await api("/api/plan/move",{key:k,dir});loadPlan();}
async function rmv(k){await api("/api/plan/remove",{key:k});loadPlan();}
async function setPref(k,p){await api("/api/plan/pref",{key:k,pref:p});loadPlan();}
async function setLang(k,l){await api("/api/plan/lang",{key:k,lang:l});loadPlan();}
async function runNow(){await api("/api/run",{});loadPlan();}
applyStatic();
loadPlan();
setInterval(loadPlan,8000);
</script>
<script src="/theme.js?v=1"></script>
</body></html>
"""


# ---------------------------------------------------------------- reader page

READER_PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>阅读器</title>
<script>(function(){try{var v=JSON.parse(localStorage.getItem("zlibthemeVars")||"null");if(v){var r=document.documentElement.style;for(var k in v){if(k!=="__mode")r.setProperty("--"+k,v[k]);}if(v.__mode)r.colorScheme=v.__mode;}}catch(e){}})();</script>
<script>
/* rAF race shim: if native requestAnimationFrame stalls (headless /
   background tab), fall back to a timer so epub.js's queue keeps moving. */
(function(){
  var orig = window.requestAnimationFrame;
  window.requestAnimationFrame = function(cb){
    var done = false;
    var t = setTimeout(function(){ if(!done){ done=true; cb(performance.now()); } }, 64);
    function fire(ts){ if(!done){ done=true; clearTimeout(t); cb(ts); } }
    if (orig) { try { orig(fire); } catch(e){ fire(performance.now()); } }
    else fire(performance.now());
  };
})();
</script>
<script src="/jszip.js"></script>
<script src="/epub.js"></script>
<style>
:root{--bg:#fff;--tx:#1a1a1a;--bar:#f2f2f2;--line:#ddd;--acc:#4da3ff;--mut:#8b98ad;--ok:#3ecf8e;--input:#fff}
body.dark{--bg:#151a22;--tx:#e8edf5;--bar:#1c2430;--line:#2a3448}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"PingFang SC","Hiragino Sans GB",sans-serif;
background:var(--bg);color:var(--tx);height:100vh;overflow:hidden}
header{position:fixed;top:0;left:0;right:0;height:48px;background:var(--bar);
border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px;
padding:0 12px;z-index:10}
header a{color:var(--acc);text-decoration:none;font-size:14px;white-space:nowrap}
header b{flex:1;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
header button{background:transparent;border:1px solid var(--line);color:var(--tx);
border-radius:6px;padding:4px 9px;font-size:13px;cursor:pointer;white-space:nowrap}
#viewer{position:fixed;top:48px;bottom:44px;left:0;right:0}
#pdfwrap{position:fixed;top:48px;bottom:0;left:0;right:0}
#pdfwrap iframe{width:100%;height:100%;border:0}
#toc{position:fixed;top:48px;bottom:44px;left:0;width:280px;max-width:80vw;
background:var(--bar);border-right:1px solid var(--line);overflow:auto;
padding:10px;z-index:9;display:none}
#toc.show{display:block}
#toc a{display:block;color:var(--tx);text-decoration:none;font-size:13px;
padding:5px 6px;border-radius:6px}
#toc a:hover{background:color-mix(in srgb, var(--acc) 18%, transparent)}
#qrmodal{position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:50;
display:none;align-items:center;justify-content:center;flex-direction:column;gap:12px}
#qrbox{background:#fff;padding:14px;border-radius:14px}
#qrbox img{width:230px;height:230px;display:block}
#qrhint{color:#fff;font-size:13px}
#qrx{position:absolute;top:14px;right:16px;background:transparent;
border:1px solid rgba(255,255,255,.45);color:#fff;border-radius:8px;
padding:4px 12px;font-size:14px;cursor:pointer}
#toc .lv1{font-weight:600}
#toc .lv2{padding-left:20px}
#toc .lv3{padding-left:36px}
#bar{position:fixed;bottom:0;left:0;right:0;height:44px;background:var(--bar);
border-top:1px solid var(--line);display:flex;align-items:center;
justify-content:center;gap:14px;z-index:10}
#bar button{background:transparent;border:1px solid var(--line);color:var(--tx);
border-radius:6px;padding:5px 14px;font-size:13px;cursor:pointer}
#loc{font-size:12px;color:var(--mut);min-width:60px;text-align:center}
#loading{position:fixed;top:48px;bottom:44px;left:0;right:0;display:flex;
align-items:center;justify-content:center;color:var(--mut);font-size:14px}
</style></head><body>
<header>
 <a href="/" id="back">← 计划</a>
 <b id="ttl"></b>
 <button onclick="chFont(-1)">A−</button>
 <button onclick="chFont(1)">A＋</button>
 <button onclick="toggleToc()" id="tocbtn">目录</button>
 <button onclick="toggleDark()">🌙</button>
 <button onclick="showQR()" id="qrb">▦</button>
 <button onclick="toggleLang()" id="langbtn">EN</button>
</header>
<div id="toc"></div>
<div id="viewer"></div>
<div id="pdfwrap" style="display:none"><iframe id="pdf"></iframe></div>
<div id="loading"></div>
<div id="bar">
 <button id="prevbtn" onclick="prev()">← 上一页</button>
 <span id="loc"></span>
 <button id="nextbtn" onclick="next()">下一页 →</button>
</div>
<div id="qrmodal">
 <button id="qrx" onclick="closeQR()">✕</button>
 <div id="qrbox"></div>
 <div id="qrhint"></div>
</div>
<script>
const file=new URLSearchParams(location.search).get("file")||"";
const ext=file.split(".").pop().toLowerCase();
const $=id=>document.getElementById(id);
const LANG=localStorage.getItem("zliblang")==="en"?"en":"zh";
const L={zh:{back:"← 计划",toc:"目录",prev:"← 上一页",next:"下一页 →",pos:"位置",openPdf:"⤢ 新窗口打开 PDF",loading:"加载中…",epubFail:"epub.js 加载失败（需要网络）",otherFmt:"此格式请用 Drive 打开：",reader:"阅读器",lang:"EN",qrT:"投屏到手机",qrHint:"手机扫码，接着读"},
         en:{back:"← Plan",toc:"TOC",prev:"← Prev",next:"Next →",pos:"Pos",openPdf:"⤢ Open PDF in new tab",loading:"Loading…",epubFail:"epub.js failed to load (network needed)",otherFmt:"This format — open in Drive: ",reader:"Reader",lang:"中文",qrT:"To phone",qrHint:"Scan with your phone to continue"}}[LANG];
$("ttl").textContent=file;
$("back").textContent=L.back;
$("tocbtn").textContent=L.toc;
$("langbtn").textContent=L.lang;
$("loading").textContent=L.loading;
$("prevbtn").textContent=L.prev;
$("nextbtn").textContent=L.next;
$("qrb").title=L.qrT; $("qrhint").textContent=L.qrHint;
document.title=file+" · "+L.reader;
function toggleLang(){localStorage.setItem("zliblang",LANG==="zh"?"en":"zh");location.reload();}
let book=null,rendition=null;
let fontPct=parseInt(localStorage.getItem("zlibfont:"+file)||"100",10);

function prev(){ if(rendition) rendition.prev(); else history.back(); }
function next(){ if(rendition) rendition.next(); else history.forward(); }
function toggleToc(){ $("toc").classList.toggle("show"); }
function readerTheme(t){
  if(rendition&&t){
    rendition.themes.register("pagetheme",{body:{background:t.c.bg+" !important",color:t.c.tx+" !important"}});
    rendition.themes.select("pagetheme");
  }
}
window.addEventListener("themechange",e=>readerTheme(e.detail));
function toggleDark(){ if(window.themeFlip) window.themeFlip(); }
function showQR(){
  const m=$("qrmodal"); m.style.display="flex";
  const box=$("qrbox"); box.innerHTML="";
  try{
    const q=qrcode(0,"M");
    q.addData(location.href);
    q.make();
    box.innerHTML=q.createImgTag(6,2);
  }catch(e){ box.textContent=String(e).slice(0,90); }
}
function closeQR(){ $("qrmodal").style.display="none"; }
$("qrmodal").addEventListener("click",e=>{ if(e.target===$("qrmodal")) closeQR(); });
function chFont(d){
  fontPct=Math.max(70,Math.min(220,fontPct+d*10));
  if(rendition) rendition.themes.fontSize(fontPct+"%");
  localStorage.setItem("zlibfont:"+file,String(fontPct));
}
window.addEventListener("keydown",e=>{
  if(e.key==="ArrowRight")next();
  if(e.key==="ArrowLeft")prev();
});

if(ext==="pdf"){
  $("viewer").style.display="none";
  $("loading").style.display="none";
  $("pdfwrap").style.display="block";
  $("pdf").src="/book/"+encodeURIComponent(file);
  $("bar").style.display="none";
  $("toc").style.display="none";
  const pl=document.createElement("a");
  pl.href="/book/"+encodeURIComponent(file);
  pl.target="_blank";
  pl.textContent=L.openPdf;
  pl.style.cssText="position:fixed;bottom:8px;right:12px;z-index:11;background:var(--bar);border:1px solid var(--line);border-radius:6px;padding:5px 10px;font-size:12px;color:var(--acc);text-decoration:none";
  document.body.appendChild(pl);
}else if(ext==="epub"){
  const E=window.ePub||window.epubjs||window.epubJS||window.epub;
  if(!E){ $("loading").textContent=L.epubFail; }
  else{
    book=E.Book?new E.Book("/book/"+encodeURIComponent(file)):E("/book/"+encodeURIComponent(file));
    rendition=book.renderTo("viewer",{width:"100%",height:"100%",spread:"none",flow:"paginated"});
    rendition.themes.fontSize(fontPct+"%");
    fetch("/api/pos?file="+encodeURIComponent(file))
      .then(r=>r.json())
      .then(d=>rendition.display(((d&&d.cfi)||localStorage.getItem("zlibpos:"+file))||undefined))
      .catch(()=>rendition.display(undefined))
      .then(()=>{ $("loading").style.display="none"; });
    rendition.on("relocated",loc=>{
      const cfi=loc.start&&loc.start.cfi;
      try{ if(cfi) localStorage.setItem("zlibpos:"+file,cfi); }catch(e){}
      if(cfi) fetch("/api/pos",{method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({file:file,cfi:cfi})}).catch(()=>{});
      const idx=loc.start&&loc.start.index;
      $("loc").textContent=(idx!=null)?(L.pos+" "+(idx+1)):"";
    });
    book.loaded.navigation.then(nav=>{
      function walk(items,lv){
        return (items||[]).map(it=>{
          const h=(it.href||"").replace(/'/g,"\\'");
          return `<a class="lv${Math.min(lv,3)}" href="#" onclick="gotoHref(event,'${h}')">${(it.label||"").replace(/</g,"&lt;")}</a>`
            +(it.subitems&&it.subitems.length?walk(it.subitems,lv+1):"");
        }).join("");
      }
      const items = Array.isArray(nav) ? nav : ((nav && nav.toc) || []);
      $("toc").innerHTML=walk(items,1);
    });
    window.gotoHref=(ev,href)=>{ ev.preventDefault(); rendition.display(href); };
    if(window.currentTheme) readerTheme(window.currentTheme());
  }
}else{
  $("loading").textContent=L.otherFmt+file;
}
</script>
<script src="/qrcode.js"></script>
<script src="/theme.js?v=1"></script>
</body></html>
"""


# ---------------------------------------------------------------- theme (color schemes)

THEME_JS = r"""// theme.js — selectable page color schemes (plan / reader / settings)
const THEMES=[
 {id:"blue",zh:"深空蓝",en:"Deep blue",mode:"dark",c:{bg:"#10141c",card:"#1a2130",line:"#2a3448",tx:"#e8edf5",mut:"#8b98ad",acc:"#4da3ff",ok:"#3ecf8e",bad:"#ff6b6b",bar:"#1c2430",input:"#0c1017"}},
 {id:"amoled",zh:"纯黑",en:"AMOLED",mode:"dark",c:{bg:"#000000",card:"#0e0e0e",line:"#272727",tx:"#eaeaea",mut:"#8a8a8a",acc:"#4da3ff",ok:"#34d399",bad:"#f87171",bar:"#101010",input:"#0a0a0a"}},
 {id:"green",zh:"墨绿",en:"Ink green",mode:"dark",c:{bg:"#0e1611",card:"#17231b",line:"#26382c",tx:"#e3efe7",mut:"#89a795",acc:"#43d787",ok:"#43d787",bad:"#ff7a6b",bar:"#1a2a20",input:"#0a120d"}},
 {id:"purple",zh:"紫夜",en:"Purple night",mode:"dark",c:{bg:"#131020",card:"#1d1830",line:"#312a4a",tx:"#ebe7f6",mut:"#998eb2",acc:"#a78bfa",ok:"#34d399",bad:"#f87171",bar:"#241d3a",input:"#0e0b18"}},
 {id:"light",zh:"纸白",en:"Paper light",mode:"light",c:{bg:"#f4f6fa",card:"#ffffff",line:"#dfe5ee",tx:"#1c2430",mut:"#5d6b80",acc:"#2f7fe0",ok:"#1fa864",bad:"#d64545",bar:"#e9edf4",input:"#ffffff"}},
 {id:"sepia",zh:"米色",en:"Sepia",mode:"light",c:{bg:"#f6f0e2",card:"#fffaf0",line:"#e3d8bf",tx:"#3d3428",mut:"#8a7d66",acc:"#b0713a",ok:"#3f9b5f",bad:"#c05545",bar:"#ece2cc",input:"#fffcf5"}}
];
(function(){
  const VARS=["bg","card","line","tx","mut","acc","ok","bad","bar","input"];
  let sel=null, cur=null;
  window.currentTheme=function(){ return cur; };
  function isEn(){ return localStorage.getItem("zliblang")==="en"; }
  function apply(id){
    cur=THEMES.find(function(t){return t.id===id})||THEMES[0];
    const r=document.documentElement.style;
    VARS.forEach(function(k){ r.setProperty("--"+k, cur.c[k]); });
    r.colorScheme=cur.mode;
    localStorage.setItem("zlibtheme",cur.id);
    const o={__mode:cur.mode};
    VARS.forEach(function(k){ o[k]=cur.c[k]; });
    localStorage.setItem("zlibthemeVars",JSON.stringify(o));
    if(sel)sel.value=cur.id;
    window.dispatchEvent(new CustomEvent("themechange",{detail:cur}));
  }
  function build(){
    const header=document.querySelector("header");
    if(!header)return;
    sel=document.createElement("select");
    sel.id="themesel";
    sel.title=isEn()?"Color scheme":"页面配色";
    sel.style.cssText="background:transparent;border:1px solid var(--line);color:var(--tx);border-radius:6px;padding:4px 6px;font-size:12px;max-width:120px";
    THEMES.forEach(function(t){
      const o=document.createElement("option");
      o.value=t.id; o.textContent=isEn()?t.en:t.zh;
      sel.appendChild(o);
    });
    sel.addEventListener("change",function(){ apply(sel.value); });
    header.appendChild(sel);
  }
  function rebuild(){
    if(!sel)return;
    sel.title=isEn()?"Color scheme":"页面配色";
    Array.from(sel.options).forEach(function(o,i){
      const t=THEMES[i];
      o.textContent=isEn()?t.en:t.zh;
    });
  }
  window.rebuildThemes=rebuild;
  window.applyTheme=apply;
  window.themeFlip=function(){ apply(cur&&cur.mode==="dark"?"light":"blue"); };
  build();
  apply(localStorage.getItem("zlibtheme")||"blue");
})();
"""


# ---------------------------------------------------------------- settings page

SETTINGS_PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>设置</title>
<script>(function(){try{var v=JSON.parse(localStorage.getItem("zlibthemeVars")||"null");if(v){var r=document.documentElement.style;for(var k in v){if(k!=="__mode")r.setProperty("--"+k,v[k]);}if(v.__mode)r.colorScheme=v.__mode;}}catch(e){}})();</script>
<style>
:root{--bg:#10141c;--card:#1a2130;--line:#2a3448;--tx:#e8edf5;--mut:#8b98ad;--acc:#4da3ff;--ok:#3ecf8e;--input:#0c1017}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"PingFang SC","Hiragino Sans GB",sans-serif;
background:var(--bg);color:var(--tx)}
header{height:48px;background:var(--card);border-bottom:1px solid var(--line);
display:flex;align-items:center;gap:10px;padding:0 12px}
header a{color:var(--acc);text-decoration:none;font-size:14px}
header b{flex:1;font-size:14px}
header button{background:transparent;border:1px solid var(--line);color:var(--tx);
border-radius:6px;padding:4px 9px;font-size:13px;cursor:pointer}
main{max-width:640px;margin:24px auto;padding:0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
label{display:block;font-size:13px;color:var(--mut);margin:14px 0 6px}
.card>label:first-child{margin-top:0}
input[type=text],select{width:100%;background:var(--input);border:1px solid var(--line);
color:var(--tx);border-radius:8px;padding:8px 10px;font-size:13px}
.hint{font-size:11px;color:var(--mut);margin-top:4px}
.check{display:flex;gap:8px;align-items:center;margin-top:16px}
.check input{width:16px;height:16px}
.check span{font-size:13px}
button.save{margin-top:18px;background:var(--acc);border:0;color:#fff;border-radius:8px;
padding:8px 18px;font-size:14px;cursor:pointer}
#msg{margin-top:10px;font-size:13px;color:var(--ok)}
button.tool{background:transparent;border:1px solid var(--line);color:var(--tx);
border-radius:8px;padding:8px 12px;font-size:13px;cursor:pointer;white-space:nowrap}
#browse{margin-top:10px;border:1px solid var(--line);border-radius:8px;padding:10px;background:var(--input)}
.crumb{font-size:12px;margin-bottom:8px}
.crumb a{color:var(--acc);text-decoration:none;cursor:pointer}
.fitem{padding:6px 8px;border-radius:6px;cursor:pointer;font-size:13px}
.fitem:hover{background:color-mix(in srgb, var(--acc) 18%, transparent)}
.acRow{display:flex;gap:8px;align-items:center;padding:7px 0;border-bottom:1px solid var(--line)}
.acRow:last-child{border-bottom:0}
button.mini2{background:transparent;border:1px solid var(--line);color:var(--mut);border-radius:6px;padding:3px 8px;font-size:11px;cursor:pointer}
button.mini2:hover{color:var(--tx);border-color:var(--acc)}
</style></head><body>
<header>
 <a href="/" id="back">← 计划</a>
 <b id="ttl">设置</b>
 <button onclick="toggleLang()" id="langbtn">EN</button>
</header>
<main><div class="card">
 <label id="l1">本地下载路径</label>
 <input type="text" id="books_dir">
 <div class="hint" id="h1">书先下载到这里，上传 Drive 后自动删除本地副本</div>
 <label id="l2">Google Drive 文件夹</label>
 <div style="display:flex;gap:8px">
  <input type="text" id="drive_remote" style="flex:1">
  <button class="tool" onclick="openBrowse()" id="browsebtn">📂 浏览</button>
  <button class="tool" onclick="showCapacity()" id="capbtn">📊</button>
 </div>
 <div class="hint" id="h2">rclone 远端路径，书最终存放处</div>
 <div id="capline" class="hint" style="display:none"></div>
 <div id="browse" style="display:none">
  <div id="crumb" class="crumb"></div>
  <div id="browseList"></div>
  <div class="hint" id="fileCount"></div>
  <div style="display:flex;gap:8px;margin-top:8px">
   <button class="save" style="margin-top:0" onclick="selHere()" id="selhere">✓ 选择此文件夹</button>
   <button class="tool" onclick="closeBrowse()" id="closebtn">关闭</button>
  </div>
 </div>
 <label id="l3">默认格式</label>
 <select id="book_formats">
  <option value="both">both</option><option value="epub">epub</option><option value="pdf">pdf</option>
 </select>
 <div class="hint" id="h3">清单某行可单独覆盖（第 4 字段）</div>
 <div class="check">
  <input type="checkbox" id="book_drive">
  <span id="l4">下载后上传 Drive 并删除本地副本</span>
 </div>
 <button class="save" onclick="save()" id="savebtn">保存</button>
 <div id="msg"></div>
 <div style="display:flex;gap:8px;margin-top:16px">
  <button class="tool" onclick="checkEnv()" id="envbtn">🔍 环境自检</button>
 </div>
 <div id="envout" style="display:none;margin-top:10px;font-size:12px;line-height:1.8"></div>
</div>
<div class="card" style="margin-top:16px">
 <label id="acT" style="margin-top:0">Z-Library 账户</label>
 <div id="acList"></div>
 <div style="display:flex;gap:8px;margin-top:12px">
  <input type="text" id="acEmail" placeholder="邮箱" style="flex:1">
  <input type="text" id="acPass" placeholder="密码" style="flex:1">
  <button class="tool" onclick="acAdd()" id="acAddBtn">＋添加</button>
 </div>
 <div style="display:flex;gap:8px;align-items:center;margin-top:8px">
  <button class="tool" onclick="acRefresh()" id="acRefBtn">🔄 刷新配额</button>
  <span id="acMsg" class="hint"></span>
 </div>
</div>
<div class="card" style="margin-top:16px">
 <label id="wT" style="margin-top:0">🔔 自动搜索订阅</label>
 <div id="wList"></div>
 <div style="display:flex;gap:8px;margin-top:12px">
  <input type="text" id="wQ" placeholder="搜索词，如 dune" style="flex:1">
  <button class="tool" onclick="wAdd()" id="wAddBtn">＋添加</button>
 </div>
 <div style="display:flex;gap:8px;align-items:center;margin-top:8px">
  <button class="tool" onclick="wRun()" id="wRunBtn">🔍 立即搜索</button>
  <span id="wMsg" class="hint"></span>
 </div>
 <div id="wOut" style="display:none;margin-top:10px;font-size:12px;line-height:1.7"></div>
</div>
<div class="card" style="margin-top:16px">
 <label id="hT" style="margin-top:0">🌐 Z-Library 域名</label>
 <div id="hList"></div>
 <div style="display:flex;gap:8px;align-items:center;margin-top:10px">
  <button class="tool" onclick="hCheck()" id="hCheckBtn">🔄 检查域名</button>
  <span id="hMsg" class="hint"></span>
 </div>
 <div id="hOut" style="display:none;margin-top:10px;font-size:12px;line-height:1.7"></div>
</div>
</main>
<script>
const $=id=>document.getElementById(id);
const LANG=localStorage.getItem("zliblang")==="en"?"en":"zh";
const T={zh:{back:"← 计划",ttl:"设置",l1:"本地下载路径",h1:"书先下载到这里，上传 Drive 后自动删除本地副本",l2:"Google Drive 文件夹",h2:"rclone 远端路径，书最终存放处",l3:"默认格式",h3:"清单某行可单独覆盖（第 4 字段）",l4:"下载后上传 Drive 并删除本地副本",save:"保存",lang:"EN",saved:"已保存 ✓",err:"保存失败",browse:"📂 浏览",selHere:"✓ 选择此文件夹",close:"关闭",filesIn:"此文件夹：{n} 个文件",loading:"加载中…",noSub:"（无子文件夹）",capLine:"Google Drive 容量：{s}",browseErr:"浏览失败：",noCap:"容量查询失败",envCheck:"🔍 环境自检",envMissing:"未找到",envDir:"下载路径可写",envRclone:"未连接（rclone config gdrive）",envFolder:"Drive 文件夹",accT:"Z-Library 账户",acEmailPh:"邮箱",acPassPh:"密码",acAdd:"＋添加",acRef:"🔄 刷新配额",accActive:"使用中",accDef:"默认",accSetDef:"设为默认账户",accQuota:"{a}/{b} · 剩 {r}",accNoQuota:"配额未知",accEmpty:"无账户 — 添加一个，或手动 zlib login",accReq:"需要邮箱和密码",accBusy:"刷新中…",accDone:"完成 ✓",accErr:"个失败",wT:"🔔 自动搜索订阅",wQPh:"搜索词，如 dune",wAdd:"＋添加",wRun:"🔍 立即搜索",wEmpty:"还没有订阅词 — 加一个，每次运行自动搜索并通知",wBusy:"搜索中…",wNone:"没有新发现",wHits:"{n} 条新发现",wReq:"输入搜索词",wErr:"搜索失败",hT:"🌐 Z-Library 域名",hCheck:"🔄 检查域名",hHealthy:"健康",hBad:"失效",hUnknown:"未检查",hCur:"当前",hFails:"连续失效 {n} 次",hEmpty:"还没检查过 — 点「检查域名」",hBusy:"检查中…",hNoChange:"全部正常，无变化",hDone:"完成 ✓"},
         en:{back:"← Plan",ttl:"Settings",l1:"Local download path",h1:"Books land here first, then upload to Drive and the local copy is deleted",l2:"Google Drive folder",h2:"rclone remote path — where books finally live",l3:"Default format",h3:"A wishlist line can override this (4th field)",l4:"Upload to Drive after download and delete the local copy",save:"Save",lang:"中文",saved:"Saved ✓",err:"Save failed",browse:"📂 Browse",selHere:"✓ Use this folder",close:"Close",filesIn:"This folder: {n} files",loading:"Loading…",noSub:"(no subfolders)",capLine:"Google Drive storage: {s}",browseErr:"Browse failed: ",noCap:"Capacity query failed",envCheck:"🔍 Check environment",envMissing:"not found",envDir:"Download path writable",envRclone:"not connected (rclone config gdrive)",envFolder:"Drive folder",accT:"Z-Library accounts",acEmailPh:"Email",acPassPh:"Password",acAdd:"＋ Add",acRef:"🔄 Refresh quota",accActive:"active",accDef:"Default",accSetDef:"Set as default account",accQuota:"{a}/{b} · {r} left",accNoQuota:"quota unknown",accEmpty:"No accounts — add one, or run zlib login",accReq:"email + password required",accBusy:"Refreshing…",accDone:"Done ✓",accErr:" failed",wT:"🔔 Watched searches",wQPh:"search term, e.g. dune",wAdd:"＋ Add",wRun:"🔍 Search now",wEmpty:"No watched terms yet — add one; searched on every run with notifications",wBusy:"Searching…",wNone:"Nothing new",wHits:"{n} new finds",wReq:"type a term",wErr:"Search failed",hT:"🌐 Z-Library domains",hCheck:"🔄 Check domains",hHealthy:"healthy",hBad:"down",hUnknown:"unchecked",hCur:"current",hFails:"down {n}×",hEmpty:"Never checked — press Check",hBusy:"Checking…",hNoChange:"All healthy, no change",hDone:"Done ✓"}}[LANG];
$("back").textContent=T.back; $("ttl").textContent=T.ttl; $("langbtn").textContent=T.lang;
$("l1").textContent=T.l1; $("h1").textContent=T.h1; $("l2").textContent=T.l2;
$("h2").textContent=T.h2; $("l3").textContent=T.l3; $("h3").textContent=T.h3;
$("l4").textContent=T.l4; $("savebtn").textContent=T.save;
$("browsebtn").textContent=T.browse; $("selhere").textContent=T.selHere;
$("closebtn").textContent=T.close; $("envbtn").textContent=T.envCheck;
$("acT").textContent=T.accT; $("acEmail").placeholder=T.acEmailPh;
$("acPass").placeholder=T.acPassPh; $("acAddBtn").textContent=T.acAdd;
$("acRefBtn").textContent=T.acRef;
$("wT").textContent=T.wT; $("wQ").placeholder=T.wQPh;
$("wAddBtn").textContent=T.wAdd; $("wRunBtn").textContent=T.wRun;
$("hT").textContent=T.hT; $("hCheckBtn").textContent=T.hCheck;
document.title=T.ttl+" · AUTO-BOOK-DOWNLOADER";
function toggleLang(){localStorage.setItem("zliblang",LANG==="zh"?"en":"zh");location.reload();}
const esc=s=>(s==null?"":String(s)).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let browsePath="gdrive:";
async function openBrowse(){ browsePath=($("drive_remote").value||"").trim()||"gdrive:"; $("browse").style.display="block"; await loadBrowse(); }
function closeBrowse(){ $("browse").style.display="none"; }
async function loadBrowse(){
  $("browseList").innerHTML='<span class="hint">'+esc(T.loading)+'</span>';
  const r=await fetch("/api/drive/browse?path="+encodeURIComponent(browsePath));
  const d=await r.json();
  if(d.error){ $("browseList").innerHTML='<span style="color:#ff6b6b;font-size:12px">'+esc(T.browseErr)+esc(d.error)+'</span>'; return; }
  browsePath=d.path;
  const segs=[{t:"gdrive:",p:"gdrive:"}];
  if(d.path!=="gdrive:"){
    const rest=d.path.slice(d.path.indexOf(":")+1).split("/").filter(Boolean);
    let a="gdrive:";
    for(const s of rest){ a=a+"/"+s; segs.push({t:s,p:a}); }
  }
  $("crumb").innerHTML=segs.map((s,i)=>(i?" / ":"")+`<a onclick="goTo('${esc(s.p)}')">${esc(s.t)}</a>`).join("");
  $("browseList").innerHTML=d.folders.length
    ? d.folders.map(f=>`<div class="fitem" onclick="goTo('${esc(f.path)}')">📁 ${esc(f.name)}</div>`).join("")
    : `<span class="hint">${esc(T.noSub)}</span>`;
  $("fileCount").textContent=T.filesIn.replace("{n}",d.files);
}
function goTo(p){ browsePath=p; loadBrowse(); }
function selHere(){ $("drive_remote").value=browsePath; closeBrowse(); }
async function showCapacity(){
  $("capline").style.display="block"; $("capline").textContent=T.loading;
  const r=await fetch("/api/drive/about"); const d=await r.json();
  $("capline").textContent=d.error? T.noCap : T.capLine.replace("{s}", d.total+" · "+d.used+" · "+d.free);
}
async function checkEnv(){
  $("envout").style.display="block";
  $("envout").innerHTML='<span class="hint">'+esc(T.loading)+'</span>';
  const r=await fetch("/api/env"); const d=await r.json();
  const line=(ok,txt)=>'<div>'+(ok?'<span style="color:var(--ok)">✓</span>':'<span style="color:#ff6b6b">✗</span>')+' '+txt+'</div>';
  let h="";
  h+=line(!!d.zlib.version,"zlib — "+esc(d.zlib.version||T.envMissing));
  h+=line(!!d.rclone.version,"rclone — "+esc(d.rclone.version||T.envMissing));
  h+=line(d.books_dir.writable,T.envDir+" — "+esc(d.books_dir.path));
  h+=line(d.drive&&d.drive.ok,"Drive — "+(d.drive&&d.drive.ok?"✓":T.envRclone));
  h+=line(d.drive_remote&&d.drive_remote.ok,T.envFolder+" — "+esc(d.drive_remote.path)+(d.drive_remote&&d.drive_remote.files!=null?"："+d.drive_remote.files:""));
  $("envout").innerHTML=h;
}
function postJSON(path,body){
  return fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}).then(r=>r.json());
}
async function acLoad(){
  const r=await fetch("/api/accounts"); const d=await r.json();
  renderAccounts(d);
}
function renderAccounts(d){
  $("acList").innerHTML=(d.accounts||[]).map(a=>{
    const q=a.quota;
    const qs=(q&&q.daily_allowed!=null)
      ? T.accQuota.replace("{a}",q.daily_amount!=null?q.daily_amount:"?").replace("{b}",q.daily_allowed).replace("{r}",q.daily_remaining!=null?q.daily_remaining:"?")
      : '<span class="hint">'+T.accNoQuota+'</span>';
    const badges=(a.active?' <span style="color:var(--ok);font-size:11px">● '+T.accActive+'</span>':'')
      +((q&&q.premium)?' <span class="hint" style="font-size:10px">★Premium</span>':'');
    return '<div class="acRow">'
      +'<span style="flex:1;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(a.email)+badges+'</span>'
      +'<span style="font-size:11px;color:var(--mut);white-space:nowrap">'+qs+'</span>'
      +(a.active?'':'<button class="mini2" onclick="acActive(\''+esc(a.email)+'\')" title="'+esc(T.accSetDef)+'">'+T.accDef+'</button>')
      +'<button class="mini2" onclick="acRemove(\''+esc(a.email)+'\')">✕</button>'
      +'</div>';
  }).join("")||'<div class="hint">'+T.accEmpty+'</div>';
}
async function acAdd(){
  const email=$("acEmail").value.trim(), password=$("acPass").value.trim();
  if(!email||!password){$("acMsg").textContent=T.accReq;return}
  const d=await postJSON("/api/accounts/add",{email,password});
  if(d.error){$("acMsg").textContent=d.error;return}
  $("acEmail").value=""; $("acPass").value=""; $("acMsg").textContent=T.accDone;
  renderAccounts(d);
}
async function acRemove(email){
  const d=await postJSON("/api/accounts/remove",{email});
  if(!d.error){$("acMsg").textContent=""; renderAccounts(d);}
}
async function acActive(email){
  const d=await postJSON("/api/accounts/active",{email});
  if(!d.error){$("acMsg").textContent=""; renderAccounts(d);}
}
async function acRefresh(){
  $("acRefBtn").disabled=true; $("acMsg").textContent=T.accBusy;
  const d=await postJSON("/api/accounts/refresh",{});
  $("acRefBtn").disabled=false;
  if(d.error){$("acMsg").textContent=d.error;return}
  const bad=(d.results||[]).filter(x=>x.error);
  $("acMsg").textContent=bad.length? (bad.length+" "+T.accErr) : T.accDone;
  renderAccounts(d);
}
async function wLoad(){
  const r=await fetch("/api/watch"); const d=await r.json();
  const terms=d.terms||[];
  $("wList").innerHTML=terms.length
    ? terms.map(t=>'<div class="acRow"><span style="flex:1;font-size:13px">🔍 '+esc(t)+'</span><button class="mini2" onclick="wRemove(\''+esc(t)+'\')">✕</button></div>').join("")
    : '<div class="hint">'+T.wEmpty+'</div>';
}
async function wAdd(){
  const q=$("wQ").value.trim();
  if(!q){$("wMsg").textContent=T.wReq;return}
  const d=await postJSON("/api/watch/add",{q});
  if(d.error){$("wMsg").textContent=d.error;return}
  $("wQ").value=""; $("wMsg").textContent=""; wLoad();
}
async function wRemove(t){
  await postJSON("/api/watch/remove",{q:t}); wLoad();
}
async function wRun(){
  $("wRunBtn").disabled=true; $("wMsg").textContent=T.wBusy;
  const d=await postJSON("/api/watch/run",{});
  $("wRunBtn").disabled=false;
  const lines=(d&&d.lines)||[];
  $("wOut").style.display="block";
  $("wOut").innerHTML=lines.length
    ? lines.map(l=>'<div>'+esc(l)+'</div>').join("")
    : '<div class="hint">'+T.wNone+'</div>';
  $("wMsg").textContent=lines.length?T.wHits.replace("{n}",lines.length):((d&&d.error)||T.wNone);
}
async function hLoad(){
  const r=await fetch("/api/hosts"); const d=await r.json();
  const cur=d.current||"";
  $("hList").innerHTML=(d.hosts||[]).length
    ? d.hosts.map(h=>{
        const ok=h.status==="healthy";
        const badge=ok?'<span style="color:var(--ok);font-size:11px">✓ '+T.hHealthy+'</span>'
          :(h.status?'<span style="color:var(--bad);font-size:11px">✗ '+T.hBad+'</span>':'<span class="hint" style="font-size:11px">'+T.hUnknown+'</span>');
        const curm=h.domain===cur?' <span style="color:var(--acc);font-size:10px">● '+T.hCur+'</span>':'';
        const fails=h.fails>0?' <span class="hint" style="font-size:10px">'+T.hFails.replace("{n}",h.fails)+'</span>':'';
        return '<div class="acRow"><span style="flex:1;font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(h.domain)+curm+'</span>'+badge+fails+'</div>';
      }).join("")
    : '<div class="hint">'+T.hEmpty+'</div>';
}
async function hCheck(){
  $("hCheckBtn").disabled=true; $("hMsg").textContent=T.hBusy;
  const d=await postJSON("/api/hosts/check",{});
  $("hCheckBtn").disabled=false;
  const lines=(d&&d.lines)||[];
  $("hOut").style.display="block";
  $("hOut").innerHTML=lines.length?lines.map(l=>'<div>'+esc(l)+'</div>').join(""):'<div class="hint">'+T.hNoChange+'</div>';
  $("hMsg").textContent=(d&&d.error)||T.hDone;
  hLoad();
}
async function load(){
  const r=await fetch("/api/settings"); const s=await r.json();
  $("books_dir").value=s.books_dir||""; $("drive_remote").value=s.drive_remote||"";
  $("book_formats").value=s.book_formats||"both"; $("book_drive").checked=(s.book_drive!=="0");
}
async function save(){
  const body={books_dir:$("books_dir").value,drive_remote:$("drive_remote").value,
              book_formats:$("book_formats").value,book_drive:$("book_drive").checked?"1":"0"};
  const r=await fetch("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const d=await r.json();
  $("msg").textContent=d.ok?T.saved:(d.error||T.err);
  if(d.ok)load();
}
load(); acLoad(); wLoad(); hLoad();
</script>
<script src="/theme.js?v=1"></script>
</body></html>
"""


LIBRARY_PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>书库</title>
<script>(function(){try{var v=JSON.parse(localStorage.getItem("zlibthemeVars")||"null");if(v){var r=document.documentElement.style;for(var k in v){if(k!=="__mode")r.setProperty("--"+k,v[k]);}if(v.__mode)r.colorScheme=v.__mode;}}catch(e){}})();</script>
<style>
:root{--bg:#10141c;--card:#1a2130;--line:#2a3448;--tx:#e8edf5;--mut:#8b98ad;--acc:#4da3ff;--ok:#3ecf8e;--input:#0c1017}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"PingFang SC","Hiragino Sans GB",sans-serif;
background:var(--bg);color:var(--tx)}
header{height:48px;background:var(--card);border-bottom:1px solid var(--line);
display:flex;align-items:center;gap:10px;padding:0 12px}
header a{color:var(--acc);text-decoration:none;font-size:14px}
header b{font-size:14px}
header input{background:var(--input);border:1px solid var(--line);color:var(--tx);
border-radius:6px;padding:4px 8px;font-size:12px;width:170px;margin-left:auto}
header button{background:transparent;border:1px solid var(--line);color:var(--tx);
border-radius:6px;padding:4px 9px;font-size:13px;cursor:pointer}
main{max-width:1100px;margin:20px auto;padding:0 16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:14px}
.bk{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;cursor:pointer}
.bk:hover{border-color:var(--acc)}
.bk .cv{width:100%;aspect-ratio:2/3;object-fit:cover;display:block;background:var(--input)}
.bk .ph{width:100%;aspect-ratio:2/3;display:flex;align-items:center;justify-content:center;font-size:42px;background:var(--input)}
.bk .mt{padding:8px 10px}
.bk .mt b{display:block;font-size:12px;line-height:1.35;max-height:2.7em;overflow:hidden}
.bk .mt span{font-size:11px;color:var(--mut)}
.fmt{display:inline-block;font-size:10px;border-radius:4px;padding:1px 6px;margin:5px 4px 0 0;color:#fff;cursor:pointer}
.f-epub{background:#2e7d5b}.f-pdf{background:#8a4baf}
.langb{display:inline-block;font-size:10px;border-radius:4px;padding:1px 6px;margin:5px 0 0 0;border:1px solid var(--line);color:var(--mut)}
#empty{color:var(--mut);font-size:13px;padding:40px 0;text-align:center}
.cats{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
.cat{font-size:11px;border:1px solid var(--line);border-radius:999px;padding:3px 10px;cursor:pointer;color:var(--mut)}
.cat.on{background:var(--acc);color:#fff;border-color:var(--acc)}
.ctag{display:inline-block;font-size:10px;border:1px solid var(--line);border-radius:4px;padding:1px 6px;margin:4px 4px 0 0;color:var(--mut);cursor:pointer}
.ctag.edit{color:var(--acc)}
</style></head><body>
<header>
 <a href="/" id="back">← 计划</a>
 <b id="ttl">书库</b>
 <input id="filt" placeholder="筛选书名 / 作者">
 <button onclick="toggleLang()" id="langbtn">EN</button>
</header>
<main>
 <div id="cats" class="cats"></div>
 <div class="grid" id="grid"></div>
 <div id="empty" style="display:none"></div>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>(s==null?"":String(s)).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const LANG=localStorage.getItem("zliblang")==="en"?"en":"zh";
const T={zh:{back:"← 计划",ttl:"书库",filtPh:"筛选书名 / 作者",empty:"书库是空的 — 先去下载几本吧",lang:"EN",catsAll:"全部",catPrompt:"分类（逗号分隔，如：科幻, 经典）"},
         en:{back:"← Plan",ttl:"Library",filtPh:"Filter title / author",empty:"Library is empty — download some books first",lang:"中文",catsAll:"All",catPrompt:"Categories (comma separated, e.g. Sci-Fi, Classic)"}}[LANG];
$("back").textContent=T.back; $("ttl").textContent=T.ttl;
$("filt").placeholder=T.filtPh; $("langbtn").textContent=T.lang;
document.title=T.ttl+" · AUTO-BOOK-DOWNLOADER";
function toggleLang(){localStorage.setItem("zliblang",LANG==="zh"?"en":"zh");location.reload();}
let DATA=[];
let CAT="";
function catsOf(b){
  return (b.category||"").split(/[,，]/).map(s=>s.trim()).filter(Boolean);
}
function allCats(){
  const m={};
  DATA.forEach(b=>catsOf(b).forEach(c=>{ m[c]=(m[c]||0)+1; }));
  return Object.entries(m).sort((a,b)=>b[1]-a[1]);
}
function renderCats(){
  const cs=allCats();
  $("cats").innerHTML='<span class="cat'+(CAT===""?" on":"")+'" onclick="setCat(\'\')">'
    +esc(T.catsAll)+' ('+DATA.length+')</span>'
    +cs.map(([c,n])=>'<span class="cat'+(CAT===c?" on":"")+'" onclick="setCat(\''+esc(c)+'\')">'
      +esc(c)+' ('+n+')</span>').join("");
}
function setCat(c){ CAT=c; renderCats(); render(); }
function editCat(key){
  const b=DATA.find(x=>x.key===key); if(!b) return;
  const v=prompt(T.catPrompt, b.category||"");
  if(v===null) return;
  postJSON("/api/cat",{key:key,category:v}).then(d=>{
    if(d&&d.books){ DATA=d.books; renderCats(); render(); }
  });
}
function tile(b){
  const cover=b.cover
    ? '<img class="cv" src="'+esc(b.cover)+'" loading="lazy" onerror="this.outerHTML=\'<div class=ph>📖</div>\'">'
    : '<div class="ph">📖</div>';
  const fmts=b.files.map(f=>'<span class="fmt f-'+esc(f.fmt)+'" onclick="event.stopPropagation();openFile(\''+esc(f.name)+'\')">'+esc(f.fmt)+'</span>').join("");
  const lang=b.lang?'<span class="langb">'+esc(b.lang)+'</span>':"";
  const cats=catsOf(b).map(c=>'<span class="ctag" onclick="event.stopPropagation();setCat(\''+esc(c)+'\')">'+esc(c)+'</span>').join("");
  const edit='<span class="ctag edit" onclick="event.stopPropagation();editCat(\''+esc(b.key)+'\')">✎</span>';
  const first=b.files[0]?b.files[0].name:"";
  return '<div class="bk" onclick="openFile(\''+esc(first)+'\')">'
    +cover
    +'<div class="mt"><b>'+esc(b.title)+'</b><span>'+esc(b.author)+'</span><br>'+lang+fmts
    +'<br>'+cats+edit
    +'</div>'
    +'</div>';
}
function openFile(name){ if(name) location.href="/reader?file="+encodeURIComponent(name); }
function render(){
  const q=$("filt").value.trim().toLowerCase();
  const list=DATA.filter(b=>(!CAT||catsOf(b).includes(CAT))
    &&(!q||((b.title||"")+" "+(b.author||"")).toLowerCase().includes(q)));
  $("grid").innerHTML=list.map(tile).join("");
  $("empty").style.display=list.length?"none":"block";
  $("empty").textContent=T.empty;
}
fetch("/api/library").then(r=>r.json()).then(d=>{ DATA=d.books||[]; renderCats(); render(); });
$("filt").addEventListener("input",render);
</script>
<script src="/theme.js?v=1"></script>
</body></html>
"""


DB_PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DB</title>
<script>(function(){try{var v=JSON.parse(localStorage.getItem("zlibthemeVars")||"null");if(v){var r=document.documentElement.style;for(var k in v){if(k!=="__mode")r.setProperty("--"+k,v[k]);}if(v.__mode)r.colorScheme=v.__mode;}}catch(e){}})();</script>
<style>
:root{--bg:#10141c;--card:#1a2130;--line:#2a3448;--tx:#e8edf5;--mut:#8b98ad;--acc:#4da3ff;--ok:#3ecf8e;--bad:#ff6b6b;--input:#0c1017}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,"PingFang SC",sans-serif;background:var(--bg);color:var(--tx)}
header{height:48px;background:var(--card);border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px;padding:0 12px}
header a{color:var(--acc);text-decoration:none;font-size:14px}
header b{font-size:14px}
header button{background:transparent;border:1px solid var(--line);color:var(--tx);border-radius:6px;padding:4px 9px;font-size:13px;cursor:pointer}
main{max-width:1200px;margin:16px auto;padding:0 14px}
.tabs{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px}
.tab{font-size:12px;border:1px solid var(--line);border-radius:999px;padding:4px 12px;cursor:pointer;color:var(--mut);background:var(--card)}
.tab.on{background:var(--acc);color:#fff;border-color:var(--acc)}
.toolbar{display:flex;gap:8px;align-items:center;margin-bottom:8px;flex-wrap:wrap}
.toolbar button{background:var(--card);border:1px solid var(--line);color:var(--tx);border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px;background:var(--card)}
table{border-collapse:collapse;width:100%;font-size:11px}
th,td{border-bottom:1px solid var(--line);border-right:1px solid var(--line);padding:4px 7px;text-align:left;white-space:nowrap;max-width:220px;overflow:hidden;text-overflow:ellipsis}
th{color:var(--mut)}
td:hover{background:color-mix(in srgb, var(--acc) 10%, transparent);cursor:pointer}
td.null{color:var(--mut);font-style:italic}
td.x{color:var(--bad);cursor:pointer;text-align:center}
.sqlbox{margin-top:14px}
textarea{width:100%;background:var(--input);border:1px solid var(--line);color:var(--tx);border-radius:8px;padding:8px;font-size:12px;font-family:ui-monospace,monospace}
.sqlbox button{margin-top:6px;background:var(--acc);border:0;color:#fff;border-radius:6px;padding:6px 14px;font-size:12px;cursor:pointer}
#sqlout{margin-top:8px;overflow-x:auto}
#sqlout table{border:1px solid var(--line);border-radius:6px}
</style></head><body>
<header>
 <a href="/" id="back">← 计划</a>
 <b id="ttl">DB 管理</b>
 <button onclick="toggleLang()" id="langbtn">EN</button>
</header>
<main>
 <div class="tabs" id="tabs"></div>
 <div class="toolbar">
  <button onclick="pagePrev()">‹</button>
  <span id="pinfo" style="font-size:11px;color:var(--mut)"></span>
  <button onclick="pageNext()">›</button>
  <button onclick="addRow()" id="addBtn">＋ 行</button>
 </div>
 <div class="wrap"><table id="grid"></table></div>
 <div class="sqlbox">
  <textarea id="sql" rows="3" placeholder="SELECT * FROM books WHERE status='done'"></textarea>
  <button onclick="runSql()" id="execBtn">▶ 执行</button>
  <div id="sqlout"></div>
 </div>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>(s==null?"":String(s)).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const LANG=localStorage.getItem("zliblang")==="en"?"en":"zh";
const T={zh:{back:"← 计划",ttl:"DB 管理",add:"＋ 行",exec:"▶ 执行",empty:"（空表）",delQ:"删除这行？",lang:"EN"},
         en:{back:"← Plan",ttl:"Database",add:"＋ Row",exec:"▶ Run",empty:"(empty table)",delQ:"Delete this row?",lang:"中文"}}[LANG];
$("back").textContent=T.back; $("ttl").textContent=T.ttl;
$("addBtn").textContent=T.add; $("execBtn").textContent=T.exec; $("langbtn").textContent=T.lang;
document.title=T.ttl+" · AUTO-BOOK-DOWNLOADER";
function toggleLang(){localStorage.setItem("zliblang",LANG==="zh"?"en":"zh");location.reload();}
function postJSON(path,body){
  return fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}).then(r=>r.json());
}
let TABLES=[], CUR="", OFF=0, LIMIT=50, ROWS=[], PKCOLS=[], COLS=[];
function tabsHtml(){
  return TABLES.map(t=>'<span class="tab'+(t.name===CUR?" on":"")+'" onclick="pickTab(\''+esc(t.name)+'\')">'
    +esc(t.name)+' ('+t.count+')</span>').join("");
}
function loadTables(){
  fetch("/api/db/tables").then(r=>r.json()).then(d=>{
    TABLES=d.tables||[];
    if(!TABLES.some(t=>t.name===CUR) && TABLES.length) CUR=TABLES[0].name;
    $("tabs").innerHTML=tabsHtml();
    loadRows();
  });
}
function pickTab(n){ CUR=n; OFF=0; $("tabs").innerHTML=tabsHtml(); loadRows(); }
function loadRows(){
  fetch("/api/db/rows?table="+encodeURIComponent(CUR)+"&offset="+OFF+"&limit="+LIMIT).then(r=>r.json()).then(d=>{
    COLS=d.cols||[]; PKCOLS=d.pks||[]; ROWS=d.rows||[];
    const total=d.total||0;
    $("pinfo").textContent=(total?(OFF+1)+"-"+Math.min(OFF+LIMIT,total):"0")+" / "+total;
    if(!ROWS.length){ $("grid").innerHTML="<tr><th>"+T.empty+"</th></tr>"; return; }
    let h="<tr>"+COLS.map(c=>"<th>"+esc(c)+"</th>").join("")+"<th>✕</th></tr>";
    h+=ROWS.map((r,i)=>"<tr>"+COLS.map(c=>cellTd(i,c,r[c])).join("")
      +'<td class="x" onclick="delRow('+i+')">✕</td></tr>').join("");
    $("grid").innerHTML=h;
  });
}
function cellTd(i,c,v){
  const cls=(v==null)?"null":"";
  const txt=(v==null)?"NULL":esc(v);
  return "<td"+(cls?' class="'+cls+'"':"")+' title="'+esc(v==null?"":v)
    +'" onclick="editCell('+i+",&quot;"+esc(c)+"&quot;)\">"+txt+"</td>";
}
function pkOf(i){ const o={}; PKCOLS.forEach(k=>o[k]=ROWS[i][k]); return o; }
function editCell(i,col){
  const v=ROWS[i][col];
  const s=prompt(col, v==null?"":String(v));
  if(s===null) return;
  postJSON("/api/db/cell",{table:CUR,pk:pkOf(i),col:col,value:s}).then(()=>loadTables());
}
function delRow(i){
  if(!confirm(T.delQ)) return;
  postJSON("/api/db/rowdel",{table:CUR,pk:pkOf(i)}).then(()=>loadTables());
}
function addRow(){
  const vals={};
  COLS.forEach(c=>{ const s=prompt(c,""); if(s!==null && s!=="") vals[c]=s; });
  if(!Object.keys(vals).length) return;
  postJSON("/api/db/rowadd",{table:CUR,values:vals}).then(()=>loadTables());
}
function pagePrev(){ OFF=Math.max(0,OFF-LIMIT); loadRows(); }
function pageNext(){ OFF+=LIMIT; loadRows(); }
function runSql(){
  const q=$("sql").value.trim(); if(!q) return;
  postJSON("/api/db/sql",{sql:q}).then(d=>{
    if(d.cols){
      let h="<tr>"+d.cols.map(c=>"<th>"+esc(c)+"</th>").join("")+"</tr>";
      h+=(d.rows||[]).map(r=>"<tr>"+d.cols.map(c=>{
        const v=r[c];
        return v==null?'<td class="null">NULL</td>':'<td title="'+esc(v)+'">'+esc(v)+'</td>';
      }).join("")+"</tr>").join("");
      $("sqlout").innerHTML="<table>"+h+"</table>";
    } else {
      $("sqlout").innerHTML='<span style="font-size:11px;color:var(--mut)">'+(d.affected!=null?d.affected+" rows":esc(d.error||"?"))+'</span>';
    }
    loadTables();
  });
}
loadTables();
</script>
<script src="/theme.js?v=1"></script>
</body></html>
"""


# ---------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            b = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/api/search":
            qs = parse_qs(u.query)
            q = (qs.get("q", [""])[0]).strip()
            count = qs.get("count", ["10"])[0]
            lang = (qs.get("lang", [""])[0]).strip()
            if not q:
                self.send_json({"results": []})
            else:
                try:
                    self.send_json(search_payload(q, int(count), lang))
                except Exception as e:
                    self.send_json({"error": str(e), "results": []})
        elif u.path == "/api/plan":
            try:
                p = plan_payload()
                p["run"] = run_status()
                self.send_json(p)
            except Exception as e:
                self.send_json({"error": str(e), "entries": []})
        elif u.path in ("/epub.js", "/jszip.js"):
            f = PROJECT / u.path.strip("/")
            if f.exists():
                data = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_json({"error": "not found"}, 404)
        elif u.path.startswith("/book/"):
            name = unquote(u.path[len("/book/"):])
            p = fetch_book(name)
            if not p:
                self.send_json({"error": "not found: " + name}, 404)
                return
            data = p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type",
                             BOOK_TYPES.get(p.suffix.lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
        elif u.path == "/reader":
            b = READER_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/settings":
            b = SETTINGS_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/api/settings":
            try:
                self.send_json(get_settings())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/drive/browse":
            qs = parse_qs(u.query)
            try:
                self.send_json(drive_browse(qs.get("path", [""])[0]))
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/drive/about":
            try:
                self.send_json(drive_about())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/env":
            try:
                self.send_json(env_status())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/accounts":
            try:
                self.send_json(accounts_list())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/library":
            try:
                self.send_json(library_payload())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/pos":
            qs = parse_qs(u.query)
            try:
                self.send_json(pos_get(qs.get("file", [""])[0]))
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/watch":
            try:
                self.send_json(watch_terms())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/hosts":
            try:
                self.send_json(hosts_payload())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/db":
            b = DB_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/api/db/tables":
            try:
                self.send_json(db_tables())
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/api/db/rows":
            qs = parse_qs(u.query)
            try:
                off = int((qs.get("offset", ["0"])[0]))
                lim = int((qs.get("limit", ["50"])[0]))
                self.send_json(db_rows(qs.get("table", [""])[0], off, lim))
            except Exception as e:
                self.send_json({"error": str(e)})
        elif u.path == "/library":
            b = LIBRARY_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/qrcode.js":
            p = PROJECT / "qrcode.js"
            b = p.read_bytes() if p.exists() else b"// qrcode.js missing\n"
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/theme.js":
            b = THEME_JS.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        try:
            if u.path == "/api/plan/add":
                self.send_json(plan_add(body.get("title", ""), body.get("author", ""),
                                        body.get("isbn", ""), body.get("pref", ""),
                                        body.get("lang", "")))
            elif u.path == "/api/plan/move":
                self.send_json(plan_move(body.get("key", ""), body.get("dir", "")))
            elif u.path == "/api/plan/pref":
                self.send_json(plan_pref(body.get("key", ""), body.get("pref", "")))
            elif u.path == "/api/plan/lang":
                self.send_json(plan_lang(body.get("key", ""), body.get("lang", "")))
            elif u.path == "/api/plan/remove":
                self.send_json(plan_remove(body.get("key", "")))
            elif u.path == "/api/run":
                self.send_json(start_run())
            elif u.path == "/api/settings":
                self.send_json(settings_save(body))
            elif u.path == "/api/accounts/add":
                self.send_json(accounts_add(body.get("email", ""),
                                            body.get("password", "")))
            elif u.path == "/api/accounts/remove":
                self.send_json(accounts_remove(body.get("email", "")))
            elif u.path == "/api/accounts/active":
                self.send_json(accounts_active(body.get("email", "")))
            elif u.path == "/api/accounts/refresh":
                self.send_json(accounts_refresh())
            elif u.path == "/api/pos":
                self.send_json(pos_set(body.get("file", ""), body.get("cfi", "")))
            elif u.path == "/api/watch/add":
                self.send_json(watch_add(body.get("q", "")))
            elif u.path == "/api/watch/remove":
                self.send_json(watch_remove(body.get("q", "")))
            elif u.path == "/api/watch/run":
                self.send_json(watch_run())
            elif u.path == "/api/hosts/check":
                self.send_json(hosts_check())
            elif u.path == "/api/cat":
                self.send_json(cat_set(body.get("key", ""), body.get("category", "")))
            elif u.path == "/api/db/cell":
                self.send_json(db_cell(body.get("table", ""), body.get("pk", {}),
                                       body.get("col", ""), body.get("value", "")))
            elif u.path == "/api/db/rowdel":
                self.send_json(db_rowdel(body.get("table", ""), body.get("pk", {})))
            elif u.path == "/api/db/rowadd":
                self.send_json(db_rowadd(body.get("table", ""), body.get("values", {})))
            elif u.path == "/api/db/sql":
                self.send_json(db_sql(body.get("sql", "")))
            else:
                self.send_json({"error": "not found"}, 404)
        except Exception as e:
            self.send_json({"error": str(e)}, 500)


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"plan server on http://0.0.0.0:{PORT}/ (project: {PROJECT})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
