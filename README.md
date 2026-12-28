# AUTO-BOOK-DOWNLOADER

Automatic book downloader for Z-Library on this Mac.

## How it works
1. `wishlist.txt` — one book per line: `Title | Author | ISBN | format | language`
   (author/ISBN/format/language optional; `format` = epub|pdf|both — omit for
   the global default `both`; `epub`/`pdf` means that format first, falling
   back to the other when Z-Library has no match; `language` = Z-Library
   language like English/Chinese/Japanese, blank = any). The plan itself
   lives in `books.db` (SQLite); wishlist.txt is the inbox/export view.
2. `download_books.py` searches Z-Library through the [`zlib` CLI](https://github.com/heartleo/zlib)
   (installed at `~/.local/bin/zlib`), scores every result (title similarity + author overlap),
   picks the best match, downloads it, renames to `Author - Title.ext`, and records state.
3. Dedupe: books already in the target folder are skipped.
4. Failures are retried on the next run; successes never repeat.
5. A daily cron job runs it and reports new/failed books to the Discord thread.

## Files
- `books.db` — SQLite: the plan (priority order), format preferences, per-format
  statuses and file paths. The single source of truth.
- `store.py` — the DB module (schema, first-run migration, inbox import, export)
- `wishlist.txt` — inbox + auto-export view: append NEW book lines here (or via
  the page / the thread); the DB re-exports the current plan back to it after
  every change
- `downloads.log` — timestamped run log
- `state.json.migrated` — retired pre-DB state (migrated on first run)
- Books land in `/Volumes/WDB4T/AIDownloads/BOOKS/`

## Usage
```sh
cd /Volumes/WDB4T/AUTO-BOOK-DOWNLOADER
python3 download_books.py --dry-run   # preview matches, no download
python3 download_books.py --limit 3   # max 3 downloads
python3 download_books.py             # full run
```

## Config (env vars, defaults shown)
- `BOOKS_DIR=/Volumes/WDB4T/AIDownloads/BOOKS`
- `ZLIB_DOMAIN=https://z-lib.gd` (run `zlib doctor` for alternatives)
- `BOOK_FORMATS=both` (`epub` | `pdf` | `both`) — global default used when a
  wishlist line has no 4th format field
- `ZLIB_BIN=zlib`

## Login
The `zlib` CLI needs a Z-Library session once:
```sh
zlib login --domain https://z-lib.gd --email YOU@EMAIL --password '***'
```
(Session is stored under `~/.config/zlib/`; afterwards all commands work headless.)

## Multiple accounts (quota rotation)
Z-Library free accounts allow ~10 downloads/day each. List accounts in
`accounts.txt` (one per line, `email | password`, keep it `chmod 600`):
```
email1@example.com | password1
email2@example.com | password2
```
The script logs in automatically and rotates to the next account when the
current one runs out of quota (checked via `zlib profile`, or on a quota
error mid-run). Daily capacity = 10 x N accounts. Without `accounts.txt`
the script just uses whatever session `zlib login` left behind.

## Settings page (:8007/settings)
⚙ button in the plan header. Persisted in books.db (meta table):
- `books_dir` — local landing path (default `/Volumes/WDB4T/AIDownloads/BOOKS`)
- `drive_remote` — rclone folder where books finally live (default `gdrive:书籍/zlib`)
- `book_formats` — default epub/pdf/both (wishlist lines override per book)
- `book_drive` — upload to Drive + delete the local copy after download (on)
DB settings win over env vars; `BOOKS_DIR`/`DRIVE_REMOTE`/etc. still apply when
no DB value is saved. The reader's local fallback also follows `books_dir`.

## DB management page (/db)
🗄 in the plan header — a mini DB browser over books.db: table tabs with live
counts, row grid (paged) where clicking a cell edits it (prompt → UPDATE by
PK, composite PKs ok), ✕ deletes, ＋行 inserts; plus a SQL console
(SELECT → result grid, DML → affected count). APIs /api/db/{tables,rows,cell,
rowdel,rowadd,sql}.

## Book categories (书类分类)
Library page: category filter chips (全部 + per-category counts), category tags
on each book (click = filter), ✎ edits them (comma-separated; stored in
`books.category`). Z-Library search carries no genre field, so categories are
user-assigned.

## Host (domain) health
Settings page → 「🌐 Z-Library 域名」: `zlib doctor --json` checks all 9
Z-Library domains; results are saved (health, http status, consecutive fails).
When the session's current domain goes bad the system re-logs into the first
healthy one automatically (`HOST x down → switched to y`), and login always
tries the saved healthy domains — a dead domain never blocks downloads.
Runs on every daily run + the 🔄 button.

## Auto-search notifications (watch)
Settings page → 「🔔 自动搜索订阅」: add search terms; every run (and the 🔍
button) searches them and reports brand-new results, plus re-searches books
whose format was `missed` — when one turns up it's re-queued automatically.
New lines land in downloads.log, so the daily report includes them. Searches
don't consume download quota.

## BookDL.app (native Mac app)
`build_app.sh` compiles `BookDL.swift` (Swift + WKWebView) → `BookDL.app` —
a native window on the management page. It owns the server: starts
`plan_server.py` when :8007 is free, kills it on quit, attaches to an
existing server otherwise. First Finder launch may need one permission click
(removable-volume access for the external drive); the window retries the load
for up to 2 minutes. Add BookDL to Login Items for boot autostart.

## Library, QR, position sync
- `/library` (📖 in the plan header) — cover wall of finished books; covers are
  stored in books.db at download time. Click a tile → reader; per-format chips
  open a specific file; client-side filter.
- Reader **▦** — QR of the current reader URL (self-hosted `qrcode.js`):
  scan with the phone → keep reading there.
- Reading position syncs through the server (`positions` table + `/api/pos`):
  any device resumes where you left off (localStorage = offline fallback).

## Color schemes
Every page header has a theme picker (6 presets: 深空蓝 / 纯黑 / 墨绿 / 紫夜 / 纸白 /
米色) — persisted per browser, epub reading colors follow the theme, 🌙 flips
dark↔light. See `THEME_JS` in plan_server.py (served at /theme.js).

## Z-Library accounts (multi-account)
`accounts.txt` — `email | password` per line. The settings page has an account
card: list with cached quota (used/allowed/remaining + ★Premium), ● active
session marker, **默认** (sets the rotation-start account), ✕ remove, ＋ add,
and **🔄 刷新配额** (logs into every account, caches its profile quota,
restores the preferred session). The downloader rotates to the next account
automatically when a download hits the quota (`ensure_account`, force=True).

## Run it on another machine / for other people
Three ways to use it:
1. **Shared** — anyone opens the URL (Tailscale `100.66.131.20:8007` or LAN
   `192.168.68.100:8007`) in a browser; nothing to install. Chrome/Edge →
   "Install site as app" gives a desktop-window feel.
2. **Own copy (macOS/Linux)** — copy this folder, install zlib + rclone,
   `./setup.sh` (env check), `./run.sh` (starts server + opens page).
3. **Own copy (Windows)** — copy the folder **locally** (not an SMB share —
   sqlite dislikes network locks), run `setup.bat` (auto-downloads embeddable
   Python ~11MB if missing, checks zlib/rclone, **registers Task Scheduler
   tasks**: `BookDL Daily` every day 09:00 = `daily.bat`, `BookDL Server` at
   logon = `serve.bat`), then `run.bat`. Automation matches the Mac cron;
   the only gap: no Discord report (results land in downloads.log /
   daily-run.log).

Each copy keeps its own books.db / accounts.txt / settings — fully independent.
Per-copy setup: zlib CLI (GitHub release tarball) + `zlib login --domain
https://z-lib.gd`; rclone + `rclone config` (Drive remote `gdrive`) for sync;
then `/settings` on the page. **🔍 环境自检** reports what's missing.

## Dependencies
- `zlib` CLI v0.0.19 (Go binary, no runtime deps)
- Python 3 stdlib only — no venv needed
