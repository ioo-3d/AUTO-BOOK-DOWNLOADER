#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AUTO-BOOK-DOWNLOADER
Reads wishlist.txt, searches Z-Library via the `zlib` CLI, downloads the best
match into BOOKS_DIR, renames files to "Author - Title.ext", dedupes, logs.

Usage:
  python3 download_books.py             # process all pending wishlist lines
  python3 download_books.py --dry-run   # search + match only, no download
  python3 download_books.py --limit 5   # cap downloads per run

Wishlist format (wishlist.txt):
  # comment lines start with #
  Title | Author | ISBN | format | language
  All fields after the title are optional:
    format   = epub | pdf | both (default both; epub/pdf = that format
               first, falling back to the other when Z-Library has no match)
    language = Z-Library language (English, Chinese, Japanese, ...);
               blank = any language

Config via environment (defaults shown):
  BOOKS_DIR=/Volumes/WDB4T/AIDownloads/BOOKS
  ZLIB_BIN=zlib
  ZLIB_DOMAIN=https://z-lib.gd
  BOOK_FORMATS=both        # epub | pdf | both
Stdlib only — no venv needed.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from difflib import SequenceMatcher
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT))
import store
from store import normalize

ACCOUNTS = PROJECT / "accounts.txt"
LOG = PROJECT / "downloads.log"

BOOKS_DIR = Path(os.environ.get("BOOKS_DIR", "/Volumes/WDB4T/AIDownloads/BOOKS"))


def _find_zlib():
    b = os.environ.get("ZLIB_BIN", "")
    if b:
        return b
    for cand in (Path.home() / ".local/bin/zlib", Path("/opt/homebrew/bin/zlib"),
                 Path("/usr/local/bin/zlib")):
        if cand.exists():
            return str(cand)
    return "zlib"


ZLIB = _find_zlib()
ZLIB_DOMAIN = os.environ.get("ZLIB_DOMAIN", "https://z-lib.gd")
FORMATS = os.environ.get("BOOK_FORMATS", "both").lower()
# Google Drive: books live in Drive, not on local disk (BOOK_DRIVE=0 disables)
RCLONE_BIN = os.environ.get("RCLONE_BIN", "rclone")
DRIVE_REMOTE = os.environ.get("DRIVE_REMOTE", "gdrive:书籍/zlib")
DRIVE_SYNC = os.environ.get("BOOK_DRIVE", "1") != "0"

ENV = {**os.environ, "ZLIB_DOMAIN": ZLIB_DOMAIN}

TITLE_MATCH_MIN = 0.55   # SequenceMatcher ratio on normalized titles
AUTHOR_MATCH_MIN = 0.5   # token overlap when author given


# ---------------------------------------------------------------- helpers

def now():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


QUIET = False


def log(msg):
    line = f"[{now()}] {msg}"
    if not QUIET:
        print(line)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run_zlib(args, timeout=180):
    cmd = [ZLIB] + args
    p = subprocess.run(cmd, capture_output=True, text=True, env=ENV, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def get_field(d, *keys):
    """Defensive field lookup: first key present with a non-empty value."""
    for k in keys:
        if k in d and d[k] not in (None, "", [], {}):
            return d[k]
    return None


# ---------------------------------------------------------------- wishlist
# (plan + statuses live in books.db via store.py; wishlist.txt is the inbox)


# ---------------------------------------------------------------- accounts

def load_accounts():
    accs = []
    if ACCOUNTS.exists():
        for raw in ACCOUNTS.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 2 and parts[0] and parts[1]:
                accs.append({"email": parts[0], "password": parts[1]})
    return accs


def parse_quota(prof):
    """Best-effort: find a remaining-quota number anywhere in the profile JSON."""
    def find(d):
        if isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) \
                        and any(t in str(k).lower() for t in ("remaining", "left", "quota")):
                    return v
            for v in d.values():
                r = find(v)
                if r is not None:
                    return r
        elif isinstance(d, list):
            for x in d:
                r = find(x)
                if r is not None:
                    return r
        return None
    return find(prof)


def login_account(a, domains=None):
    doms = domains or [ZLIB_DOMAIN]
    err = ""
    for d in doms:
        rc, out, err = run_zlib(["login", "--domain", d,
                                 "--email", a["email"],
                                 "--password", a["password"]])
        if rc == 0:
            return True, ""
    return False, err.strip()[:160]


def ensure_account(con, force=False):
    """Make sure a usable Z-Library session exists; rotate accounts on quota
    exhaustion (force=True) or missing login. Returns True if usable."""
    accs = load_accounts()
    if not accs:
        return True  # rely on an existing manual `zlib login` session
    idx = int(store.get_meta(con, "account_index") or 0) % len(accs)
    if not force:
        rc, out, err = run_zlib(["profile", "--json"])
        if rc == 0:
            try:
                q = parse_quota(json.loads(out))
            except Exception:
                q = None
            if q is None or q > 0:
                return True  # current session still has quota
            log(f"account {store.get_meta(con, 'account_email') or '?'} "
                f"quota exhausted ({q})")
    for _ in range(len(accs)):
        a = accs[idx % len(accs)]
        doms = [ZLIB_DOMAIN]
        for d in store.hosts_healthy(con):
            if d not in doms:
                doms.append(d)
        ok, err = login_account(a, doms)
        if ok:
            if store.get_meta(con, "account_email") != a["email"]:
                log(f"account switch -> {a['email']}")
            store.set_meta(con, "account_index", str(idx % len(accs)))
            store.set_meta(con, "account_email", a["email"])
            return True
        log(f"login failed for {a['email']}: {err}")
        idx += 1
    return False


# ---------------------------------------------------------------- matching

def result_title(r):
    t = get_field(r, "title", "name")
    return t if isinstance(t, str) else ""


def result_authors(r):
    a = get_field(r, "authors", "author", "creator")
    if isinstance(a, str):
        return [a]
    if isinstance(a, list):
        out = []
        for x in a:
            if isinstance(x, str):
                out.append(x)
            elif isinstance(x, dict):
                v = get_field(x, "name", "title", "author")
                if isinstance(v, str):
                    out.append(v)
        return out
    return []


def result_id(r):
    i = get_field(r, "id", "book_id")
    if i is None:
        return None
    return str(i)


def result_extensions(r):
    e = get_field(r, "extensions", "extension", "formats", "files")
    exts = []
    if isinstance(e, str):
        exts = [x.strip(".") for x in e.split(",")]
    elif isinstance(e, list):
        for x in e:
            if isinstance(x, str):
                exts.append(x.strip(".").lower())
            elif isinstance(x, dict):
                v = get_field(x, "extension", "ext", "format", "name")
                if isinstance(v, str):
                    exts.append(v.strip(".").lower())
    return [x for x in exts if x]


def score_result(r, title, author):
    nt = normalize(result_title(r))
    if not nt:
        return 0.0, "no title"
    title_score = SequenceMatcher(None, normalize(title), nt).ratio()
    reasons = [f"title={title_score:.2f}"]
    if title_score < TITLE_MATCH_MIN:
        return 0.0, "; ".join(reasons)
    score = title_score
    if author:
        ra = " ".join(result_authors(r))
        ta, ta_n = set(normalize(author).split()), set(normalize(ra).split())
        if ta and ta_n:
            overlap = len(ta & ta_n) / len(ta)
            reasons.append(f"author={overlap:.2f}")
            if overlap < AUTHOR_MATCH_MIN:
                return 0.0, "; ".join(reasons)
            score += 0.3 * overlap
    exts = [e for e in result_extensions(r) if e in ("epub", "pdf", "mobi")]
    if "epub" in exts:
        score += 0.05
    return score, "; ".join(reasons)


def search_results(entry):
    """Search Z-Library for the entry; return (results_list, error).

    Runs title-only and title+author queries and merges results (deduped by
    id): Z-Lib full-text ranking can push the exact title out when the author
    words are appended, so both queries are needed for reliable matching.
    """
    queries = []
    if entry["isbn"]:
        queries.append(entry["isbn"])
    queries.append(entry["title"])
    if entry["author"]:
        queries.append(" ".join([entry["title"], entry["author"]]))
    lang = (entry.get("lang") or "").strip()
    seen, last_err = {}, ""
    # language-filtered pass first; fall back to unfiltered when it yields nothing
    for lg in ([lang] if lang else []) + [""]:
        for q in queries:
            args = ["search", q, "--json", "--count", "20"]
            if lg:
                args += ["--language", lg]
            rc, out, err = run_zlib(args)
            if rc != 0:
                last_err = f"search rc={rc}: {err.strip()[:120]}"
                continue
            try:
                data = json.loads(out)
            except Exception as e:
                last_err = f"bad json: {e}"
                continue
            results = data if isinstance(data, list) else data.get("results", data.get("books", []))
            for r in results:
                rid = result_id(r)
                if rid and rid not in seen:
                    seen[rid] = r
        if seen:
            break
    if not seen:
        return None, last_err or "no results"
    return list(seen.values()), ""


def best_for_format(results, title, author, fmt):
    """Highest-scoring result whose extension includes fmt."""
    best, best_score, best_reason = None, 0.0, "no results"
    for r in results:
        if fmt not in result_extensions(r):
            continue
        s, why = score_result(r, title, author)
        if s > best_score:
            best, best_score, best_reason = r, s, why
    return best, best_score, best_reason


# ---------------------------------------------------------------- download

def sanitize(name):
    name = re.sub(r'[\\/:*?"<>|]', " ", name)
    return re.sub(r"\s+", " ", name).strip()


def existing_in_books():
    """Map normalized stem -> set of extensions already in BOOKS_DIR."""
    out = {}
    if BOOKS_DIR.exists():
        for p in BOOKS_DIR.iterdir():
            if p.suffix.lower() in (".epub", ".pdf", ".mobi", ".djvu", ".zip"):
                out.setdefault(normalize(p.stem), set()).add(p.suffix.lower().lstrip("."))
    return out


def download_ref(ref, dry=False):
    args = ["download", ref, "--dir", str(BOOKS_DIR), "--json"]
    if dry:
        return 0, "{}", ""
    BOOKS_DIR.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in BOOKS_DIR.iterdir()} if BOOKS_DIR.exists() else set()
    rc, out, err = run_zlib(args, timeout=600)
    if rc != 0:
        return rc, out, err
    # prefer parsed JSON path; else newest file
    try:
        data = json.loads(out)
        for k in ("path", "file", "saved", "filename"):
            if isinstance(data, dict) and data.get(k):
                p = Path(data[k])
                if p.exists():
                    return rc, str(p), ""
    except Exception:
        pass
    if BOOKS_DIR.exists():
        after = [p for p in BOOKS_DIR.iterdir() if p.name not in before and p.is_file()]
        if after:
            newest = max(after, key=lambda p: p.stat().st_mtime)
            return rc, str(newest), ""
    return rc, out, err


def rename_book(path, entry):
    p = Path(path)
    author = sanitize(entry["author"]) if entry["author"] else ""
    title = sanitize(entry["title"])
    if author and title:
        new = BOOKS_DIR / f"{author} - {title}{p.suffix}"
    else:
        new = BOOKS_DIR / f"{title}{p.suffix}"
    if new.exists() and new != p:
        i = 2
        while new.exists():
            new = BOOKS_DIR / f"{author} - {title} ({i}){p.suffix}" if author else \
                  BOOKS_DIR / f"{title} ({i}){p.suffix}"
            i += 1
    p.rename(new)
    return new


# ---------------------------------------------------------------- main

def drive_sync(con):
    """Upload done books that have no Drive link yet, record the link, then
    delete the local copy — books live in Google Drive, not on local disk."""
    if not DRIVE_SYNC:
        return 0
    rclone = RCLONE_BIN if Path(RCLONE_BIN).exists() else \
        (shutil.which("rclone") or str(Path.home() / ".local/bin/rclone"))
    if not Path(rclone).exists():
        return 0
    rows = con.execute(
        "SELECT bf.key, bf.fmt, bf.path, bf.reason FROM book_files bf "
        "WHERE bf.status='done' AND (bf.remote IS NULL OR bf.remote='') "
        "AND bf.path != ''").fetchall()
    if not rows:
        return 0

    def rj(args, timeout=120):
        p = subprocess.run([rclone] + args, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout

    def remote_ids():
        rc, out = rj(["lsjson", DRIVE_REMOTE, "--max-depth", "1"])
        if rc != 0:
            return {}
        try:
            return {it["Name"]: it["ID"] for it in json.loads(out) if not it["IsDir"]}
        except Exception:
            return {}

    idmap = remote_ids()
    synced = 0
    for r in rows:
        key, fmt, path = r["key"], r["fmt"], r["path"]
        if not path or not Path(path).exists():
            continue
        name = Path(path).name
        if name not in idmap:
            rc2, _ = rj(["copyto", path, f"{DRIVE_REMOTE}/{name}"], timeout=300)
            if rc2 != 0:
                log(f"DRIVE FAIL: {name}")
                continue
            idmap = remote_ids()
        fid = idmap.get(name)
        if not fid:
            log(f"DRIVE FAIL (no id): {name}")
            continue
        link = f"https://drive.google.com/file/d/{fid}/view"
        store.set_file_status(con, key, fmt, "done", path=path,
                              reason=r["reason"] or "", remote=link)
        try:
            Path(path).unlink()
        except Exception:
            pass
        synced += 1
        log(f"DRIVE OK: {name} -> {link}")
    return synced


# ---------------------------------------------------------------- watch search

def watch_search(con):
    """Auto-search notifications: (a) subscribed terms -> brand-new results;
    (b) books whose format was 'missed' -> re-search, and when one turns up
    it is re-queued (pending) and announced. Returns the notification lines
    (also written to the log)."""
    lines = []
    for q in store.watch_list(con):
        results, _ = search_results({"title": q, "author": "", "isbn": "",
                                     "lang": ""})
        if not results:
            continue
        n = 0
        for r in results:
            rid = result_id(r)
            if rid and not store.watch_is_seen(con, q, rid):
                store.watch_mark(con, q, rid)
                n += 1
                if n <= 5:
                    au = get_field(r, "authors", "author") or ""
                    if isinstance(au, list):
                        au = au[0] if au else ""
                    au = str(au).split(",")[0].strip()
                    ext = get_field(r, "extension", "ext") or "?"
                    lines.append(f"WATCH「{q}」: {result_title(r)}"
                                 + (f" — {au}" if au else "") + f" ({ext})")
    for e in store.list_books(con):
        entry = {"title": e["title"], "author": e.get("author", ""),
                 "isbn": e.get("isbn", ""), "lang": e.get("lang", "")}
        for f in ("epub", "pdf"):
            fr = (e.get("files") or {}).get(f) or store.get_file(con, e["key"], f)
            if (fr or {}).get("status") != "missed":
                continue
            if store.watch_is_seen(con, "@retry", f"{e['key']}:{f}"):
                continue
            results, _ = search_results(entry)
            best, score, _why = (best_for_format(results, e["title"],
                                                 e.get("author", ""), f)
                                 if results else (None, 0.0, ""))
            if best is not None and score >= 1.0:
                store.watch_mark(con, "@retry", f"{e['key']}:{f}")
                store.set_file_status(con, e["key"], f, "pending")
                lines.append(f"RETRY「{e['title']}」{f}: available — "
                             f"{result_title(best)} → queued")
    for ln in lines:
        log(ln)
    return lines


def current_host():
    try:
        p = Path.home() / ".config/zlib/session.json"
        return json.loads(p.read_text(encoding="utf-8")).get("domain", "")
    except Exception:
        return ""


def host_check(con):
    """`zlib doctor --json` -> save per-domain health; rotate the session to
    a healthy domain when the current one went bad. Returns lines."""
    rc, out, err = run_zlib(["doctor", "--json"], timeout=60)
    if rc != 0:
        log(f"HOST check failed: {err.strip()[:80]}")
        return []
    try:
        rows = json.loads(out)
    except Exception:
        return []
    lines = []
    prev = dict(store.hosts_map(con))
    for i, r in enumerate(rows):
        dom = r.get("domain", "")
        st = r.get("status", "")
        if not dom or not st:
            continue
        store.hosts_save(con, dom, st, r.get("http_status"), i)
        old = prev.get(dom)
        if old and old != st:
            lines.append(f"HOST {dom}: {old} → {st}")
    cur = current_host()
    healthy = store.hosts_healthy(con)
    if cur and healthy and cur not in healthy:
        done = False
        for a in load_accounts():
            for d in healthy:
                if d == cur:
                    continue
                rc2, _, _ = run_zlib(["login", "--domain", d,
                                      "--email", a["email"],
                                      "--password", a["password"]], timeout=45)
                if rc2 == 0:
                    lines.append(f"HOST {cur} down → switched to {d} ({a['email']})")
                    store.set_meta(con, "current_host", d)
                    done = True
                    break
            if done:
                break
        if not done:
            lines.append(f"HOST {cur} down — no healthy domain could log in")
    for ln in lines:
        log(ln)
    return lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--watch-only", action="store_true")
    ap.add_argument("--hosts-only", action="store_true")
    args = ap.parse_args()

    con = store.init()
    # download settings: DB (UI at /settings) wins, then env vars, then defaults
    eff, saved = store.get_settings(con)
    for k, envk in (("books_dir", "BOOKS_DIR"), ("drive_remote", "DRIVE_REMOTE"),
                    ("book_formats", "BOOK_FORMATS"), ("book_drive", "BOOK_DRIVE")):
        if k not in saved and os.environ.get(envk):
            eff[k] = os.environ[envk]
    global BOOKS_DIR, FORMATS, DRIVE_SYNC, DRIVE_REMOTE
    BOOKS_DIR = Path(eff["books_dir"])
    FORMATS = (eff["book_formats"]
               if eff["book_formats"] in ("epub", "pdf", "both") else "both")
    DRIVE_SYNC = eff["book_drive"] != "0"
    DRIVE_REMOTE = eff["drive_remote"] or "gdrive:书籍/zlib"
    added = store.import_inbox(con)
    if added:
        log(f"inbox: imported {added} new wishlist line(s) into books.db")
    books = store.list_books(con)
    if not books:
        log("plan empty — nothing to do")
        return
    if not ensure_account(con):
        log("no usable Z-Library account — fill accounts.txt or run `zlib login`")
        return

    if args.watch_only or args.hosts_only:
        global QUIET
        QUIET = True
        fn = watch_search if args.watch_only else host_check
        for ln in fn(con):
            print(ln)
        return
    existing = existing_in_books()
    downloaded = 0

    for e in books:
        if args.limit and downloaded >= args.limit:
            log(f"limit reached ({args.limit}); {len(books)} books in plan")
            break

        key = e["key"]
        # format preference: per-book pref wins, else global BOOK_FORMATS
        pref = (e.get("pref") or FORMATS).lower()
        if pref == "pdf":
            chain = ["pdf", "epub"]        # pdf first, epub as fallback
        elif pref == "both":
            chain = ["epub", "pdf"]        # keep both when available
        else:
            chain = ["epub", "pdf"]        # epub first, pdf as fallback
        both_mode = pref == "both"

        # stems this book would get inside BOOKS_DIR
        stems = {normalize(e["title"])}
        if e["author"]:
            stems.add(normalize(f"{e['author']} - {e['title']}"))

        def have_exts():
            have = set()
            for s in stems:
                have |= existing.get(s, set())
            return have

        def fstatus(f):
            fr = e["files"].get(f)
            if fr is None:
                fr = store.get_file(con, key, f)
            return (fr or {}).get("status")

        def fset(f, status, path="", reason=""):
            store.set_file_status(con, key, f, status, path, reason)
            e["files"][f] = {"status": status, "path": path, "reason": reason}

        results = None      # lazy search: only when a format needs matching
        serr = ""
        got = 0
        idx = 0
        while idx < len(chain):
            f = chain[idx]
            status = fstatus(f)
            if status in ("done", "skipped"):
                idx += 1
                continue
            if status == "missed":
                idx += 1                  # both: absent; priority: fall through
                continue
            if f in have_exts():
                fset(f, "done", reason="already in BOOKS_DIR")
                log(f"SKIP ({f} exists): {e['title']}")
                if not both_mode:
                    for g in chain[idx + 1:]:
                        fset(g, "skipped")
                idx += 1
                continue
            if results is None:
                results, serr = search_results(e)
                if results is None:
                    for g in chain[idx:]:
                        if fstatus(g) in (None, "", "failed"):
                            fset(g, "failed", reason=serr)
                    store.set_book_status(con, key, "failed", serr)
                    store.bump_attempts(con, key)
                    log(f"MISS: {e['title']} — {serr}")
                    break

            best, score, why = best_for_format(results, e["title"], e["author"], f)
            if best is not None:
                cov = get_field(best, "cover", "image", "cover_url")
                if isinstance(cov, str) and cov:
                    store.set_cover(con, key, cov)
            if best is None:
                fset(f, "missed", reason=f"no {f} match ({why})")
                log(f"NO {f.upper()}: {e['title']} — {why}")
                idx += 1                  # priority mode: next chain format
                continue
            ref = result_id(best)
            log(f"MATCH {f} ({score:.2f}, {why}): {e['title']} -> {result_title(best)}"
                + (f" by {', '.join(result_authors(best))}" if result_authors(best) else ""))
            if args.dry_run:
                fset(f, "matched")
                got += 1
                idx += 1
                if not both_mode:
                    break
                continue

            rc, out, err = download_ref(ref, dry=False)
            if rc != 0 and load_accounts() and re.search(r"quota|limit|reach", err, re.I):
                log(f"quota hit ({err.strip()[:80]}) — rotating account")
                if ensure_account(con, force=True):
                    rc, out, err = download_ref(ref, dry=False)
            if rc != 0 or not out.strip():
                fset(f, "failed", reason=f"download rc={rc}: {err.strip()[:120]}")
                log(f"FAIL {f}: {e['title']} — rc={rc} {err.strip()[:120]}")
                idx += 1
                if not both_mode:
                    break                 # retry same format next run
                continue

            new_path = rename_book(out, e)
            real_ext = new_path.suffix.lower().lstrip(".")
            fset(f, "done", path=str(new_path))
            for s in stems:
                existing.setdefault(s, set()).add(real_ext)
            got += 1
            downloaded += 1
            log(f"OK: {new_path}")
            if not both_mode:
                for g in chain[idx + 1:]:
                    fset(g, "skipped")
                break
            idx += 1

        statuses = [fstatus(f) for f in chain]
        if any(s == "matched" for s in statuses):
            store.set_book_status(con, key, "matched")
        elif all(s in ("done", "missed", "skipped") for s in statuses):
            store.set_book_status(
                con, key,
                "done" if any(s == "done" for s in statuses) else "missed")
        else:
            store.set_book_status(con, key, "failed")
        if got == 0:
            store.bump_attempts(con, key)

    store.export_txt(con)

    synced = drive_sync(con)
    if synced:
        log(f"drive sync: {synced} file(s) uploaded to {DRIVE_REMOTE}")

    # quota report
    rc, out, err = run_zlib(["profile", "--json"])
    if rc == 0:
        try:
            prof = json.loads(out)
            log(f"quota: {json.dumps(prof, ensure_ascii=False)[:200]}")
        except Exception:
            pass

    # auto-search notifications (watch terms + missed retries)
    try:
        watch_search(con)
    except Exception as ex:
        log(f"watch error: {ex}")

    # host health (zlib doctor) + rotate off a dead domain
    try:
        host_check(con)
    except Exception as ex:
        log(f"host check error: {ex}")

    log(f"run complete: {downloaded} downloaded this run")


if __name__ == "__main__":
    main()
