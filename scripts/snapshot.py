#!/usr/bin/env python3
"""
Ingredient snapshot, built for very large tables (hundreds of thousands of recipes).
For every VISIBLE recipe it compares the ingredient list on the author's web page with the ingredients
associated with it in my database. Read-only on the database, except two commands: `fill-apply --yes`
(ingredients on hidden recipes that have none, only after I approve) and `stamp --yes` (a missing
updated_at on visible recipes, which /ingredient-workflow's syncer runs automatically after `sync`).

    python3 scripts/snapshot.py sync                 # database side: new / changed (your cleanups) / gone recipes
    python3 scripts/snapshot.py sync --full          # force a full table scan
    python3 scripts/snapshot.py sync --fresh         # start the whole snapshot over
    python3 scripts/snapshot.py fill-sync            # hidden recipes with no ingredients (reads the recipe table)
    python3 scripts/snapshot.py fetch --limit 1000 --hidden-limit 100   # read pages by script, in parallel
    python3 scripts/snapshot.py todo --limit 50 --hidden-limit 100  # pages the script couldn't read -> data/ingredients/snapshot/todo.json for agents
    python3 scripts/snapshot.py build --groups 5     # take in agent results, compare what changed, write the outputs
    python3 scripts/snapshot.py export               # every compared recipe -> data/ingredients/snapshot/comparison.jsonl
    python3 scripts/snapshot.py export --status differs
    python3 scripts/snapshot.py fill-plan --limit 100  # hidden recipes: author ingredients -> my ingredients -> fill_plan.json
    python3 scripts/snapshot.py fill-apply --yes     # WRITES: saves fill_plan.json's ingredients on those hidden recipes
    python3 scripts/snapshot.py stamp --dry-run      # how many visible recipes have no updated_at (no database)
    python3 scripts/snapshot.py stamp --yes          # WRITES: sets updated_at on those recipes only, if still missing
    python3 scripts/snapshot.py rules-input          # every line that needs a mapping rule -> rules_input-K.json groups
    python3 scripts/snapshot.py rules-check --groups 4   # merge + validate rules_proposed-K.json -> rules_final.json, with each rule's effect,
                                                     # plus saved rules whose line/ingredient no longer exists
    python3 scripts/snapshot.py rules-apply --skip 3 # save the final rules and drop the stale ones (minus 3) in ingredient_mapper.json

Storage: data/ingredients/snapshot/snapshot.db (SQLite). Every step updates rows instead of rewriting big files, so a
run's cost depends on what changed, not on the size of the table.

sync (reads the recipe and ingredient tables)
  - Parallel scan (16 segments), only the attributes it needs.
  - Change detection: each recipe's name, url and ingredient ids are fingerprinted; a different fingerprint
    than last time = you changed that recipe (counted as `changed`), and it is compared again on `build`.
  - `updated_at` (optional, per recipe): my API sets it on the recipes it changes; older recipes may not
    have one. Formats understood: ISO 8601 text ("2026-12-16T18:04:00Z", "…+00:00", "…-05:00", no zone,
    date only) and numbers (epoch seconds or milliseconds); the formats seen are remembered between runs.
    Once at least one recipe has it, scans are incremental: only recipes whose updated_at is later than the
    last sync (minus 15 minutes; 14 hours when timestamps carry local offsets) are read, so changes made
    through the API (edits, hiding) are picked up every run.
    A full scan still runs when: it's the first sync, the last full scan is 7 days old, the ingredient
    table changed, no recipe has updated_at, or --full is given. Only a full scan sees recipes without
    updated_at that changed (edits made outside the API) and recipes deleted outright.
fetch (no database; reads public web pages)
  - Pages never read (or whose URL changed), in parallel (24 at a time, at most 2 per website, a short pause
    between requests to the same site), at most --limit per run and at most --max-seconds.
  - Reads the schema.org Recipe structured data (JSON-LD `recipeIngredient`) most food blogs publish.
  - ok = ingredient lines found; needs_reader = page has no structured list or refused the script (an agent
    reads it); gone = 404/410, unknown host, or redirected to the homepage.
todo: the next --limit `needs_reader` pages, in groups of 10, for ingredient-reader agents (mode snapshot).
build --groups G
  - Takes in data/ingredients/snapshot/reader-1.json … reader-G.json (only URLs that were in todo.json).
  - Compares only recipes whose database side, page, or matching rules changed since they were last compared.
  - A page line becomes an ingredient by, in order: your fix in data/ingredients/ingredient_mapper.json (source "you"),
    the reader's picks (agent-read pages), the line's saved mapper entry, the script's word match.
  - Writes this_run.json (pages read this run, as {"recipe", "author_ingredients",
    "food_recipe_finder_ingredients"}), report.md, and prints a JSON summary.

Settings come from .env: RECIPE_TABLE, INGREDIENT_TABLE, DB_REGION_NAME (read by the script; never by Claude).
Exit codes: 0 ok, 1 bad input/settings, 2 table problem, 3 AWS error.
"""
import argparse
import hashlib
import html
import ipaddress
import json
import queue
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import copy
from collections import ChainMap, Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mapper as mp  # noqa: E402  (same .env handling, table access, URL and line rules)

SNAP_DIR = mp.INGREDIENTS_DIR / "snapshot"
DB_FILE = SNAP_DIR / "snapshot.db"
TODO_FILE = SNAP_DIR / "todo.json"
THIS_RUN_FILE = SNAP_DIR / "this_run.json"
REPORT_FILE = SNAP_DIR / "report.md"
EXPORT_FILE = SNAP_DIR / "comparison.jsonl"

SCAN_SEGMENTS = 16
FETCH_WORKERS = 24
PER_HOST = 2                 # requests at the same time to one website
HOST_PAUSE = 0.5             # seconds between requests to the same website (per slot)
MAX_PAGE_BYTES = 3_000_000
MAX_FETCH = 20_000
MAX_TODO = 200
MAX_HIDDEN = 100             # hidden recipes with no ingredients handled per run (/ingredient-workflow count)
GROUP_SIZE = 10
MAX_LINES = 150
FULL_EVERY_DAYS = 7
CURSOR_OVERLAP = timedelta(minutes=15)
REPORT_ROWS = 200
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15"

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS ingredients(ingredient_id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recipes(
  recipe_id TEXT PRIMARY KEY, name TEXT, url TEXT, url_key TEXT, db_json TEXT, db_hash TEXT,
  updated_at TEXT, seen_run INTEGER, changed_run INTEGER);
CREATE TABLE IF NOT EXISTS pages(
  recipe_id TEXT PRIMARY KEY, url_key TEXT, status TEXT, source TEXT, lines_json TEXT, page_hash TEXT,
  run INTEGER, read_on TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS results(
  recipe_id TEXT PRIMARY KEY, basis TEXT, status TEXT, diff_count INTEGER, coverage REAL,
  site_json TEXT, on_site_only_json TEXT, db_only_json TEXT, unmapped_json TEXT, run INTEGER);
CREATE TABLE IF NOT EXISTS hidden(
  recipe_id TEXT PRIMARY KEY, name TEXT, url TEXT, url_key TEXT, seen_run INTEGER);
CREATE INDEX IF NOT EXISTS pages_status ON pages(status);
CREATE INDEX IF NOT EXISTS results_status ON results(status, diff_count);
"""


# ---------- small helpers ----------
def now():
    return datetime.now(timezone.utc)


def sha(*parts):
    return hashlib.sha1("\x1f".join(parts).encode()).hexdigest()


def open_db():
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_FILE)
    con.executescript(SCHEMA)
    return con


def meta(con, key, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(con, key, value):
    con.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))


def current_run(con):
    return int(meta(con, "run", "0"))


def rel(p):
    return str(Path(p).relative_to(mp.ROOT))


def dumps(data):
    """Compact JSON for the database (no spaces): keeps snapshot.db small at hundreds of thousands of rows."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def is_visible(item):
    """Visible means `visible` is exactly True (not "true", not 1) and the recipe isn't removed."""
    return item.get("visible") is True and not item.get("remove")


# ---------- updated_at: whatever format my API writes ----------
EPOCH_MS_FROM = Decimal(100_000_000_000)  # numbers at or above this are epoch milliseconds, below are seconds
OFFSET_OVERLAP = timedelta(hours=14)      # extra look-back when timestamps carry non-UTC offsets


def updated_at_kind(v):
    """'iso' | 'iso_offset' (a non-UTC offset such as -05:00) | 'epoch_s' | 'epoch_ms' | None (missing/unreadable)."""
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return "epoch_ms" if Decimal(v) >= EPOCH_MS_FROM else "epoch_s"
    if isinstance(v, str) and v.strip():
        t = v.strip()
        try:
            d = datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith(("Z", "z")) else t)
        except ValueError:
            return None
        return "iso_offset" if d.utcoffset() not in (None, timedelta(0)) else "iso"
    return None


def iso_style_of(v):
    """How a timestamp string ends: 'z' (…Z), 'offset' (…+00:00) or 'naive' (no zone)."""
    t = v.strip()
    if t.endswith(("Z", "z")):
        return "z"
    return "offset" if re.search(r"[+-]\d\d:?\d\d$", t) else "naive"


def incremental_filter(cursor, kinds, iso_style):
    """Scan filter: updated_at later than the cursor, in every format seen in the table."""
    from boto3.dynamodb.conditions import Attr
    since = datetime.fromisoformat(cursor)
    if "iso_offset" in kinds:  # local times compare as text in the wrong order by up to 14 hours: look further back
        since -= OFFSET_OVERLAP
    parts = []
    if kinds & {"iso", "iso_offset"}:
        # strings compare as text, so write the cursor the way the table writes its timestamps
        text = {"offset": since.isoformat(timespec="seconds"),
                "naive": since.replace(tzinfo=None).isoformat(timespec="seconds")}.get(
                    iso_style, since.strftime("%Y-%m-%dT%H:%M:%SZ"))
        parts.append(Attr("updated_at").gt(text))
    if "epoch_s" in kinds:
        parts.append(Attr("updated_at").between(Decimal(int(since.timestamp())), EPOCH_MS_FROM - 1))
    if "epoch_ms" in kinds:
        parts.append(Attr("updated_at").gt(Decimal(int(since.timestamp() * 1000))))
    cond = parts[0]
    for part in parts[1:]:
        cond = cond | part
    return cond


# ---------- sync: the database side ----------
def parallel_scan(region, table_name, scan_kwargs):
    """Yield items from a parallel scan; each segment has its own boto3 session (they aren't thread-safe)."""
    import boto3
    q, done, errors = queue.Queue(maxsize=64), object(), []

    def segment(i):
        try:
            table = boto3.session.Session().resource("dynamodb", region_name=region).Table(table_name)
            kw = dict(scan_kwargs, Segment=i, TotalSegments=SCAN_SEGMENTS)
            while True:
                resp = table.scan(**kw)
                q.put(resp.get("Items", []))
                if "LastEvaluatedKey" not in resp:
                    break
                kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        except Exception as e:  # handed to the main thread
            errors.append(e)
        finally:
            q.put(done)

    threads = [threading.Thread(target=segment, args=(i,), daemon=True) for i in range(SCAN_SEGMENTS)]
    for t in threads:
        t.start()
    finished = 0
    while finished < SCAN_SEGMENTS:
        got = q.get()
        if got is done:
            finished += 1
            continue
        yield from got
    if errors:
        raise errors[0]


def scanned_visible_with(kind_counts):
    return sum(v for k, v in kind_counts.items() if k != "missing")


def cmd_sync(a, explicit, loaded):
    if a.fresh:
        for p in [DB_FILE, Path(f"{DB_FILE}-wal"), Path(f"{DB_FILE}-shm"), TODO_FILE, THIS_RUN_FILE, REPORT_FILE,
                  EXPORT_FILE, *SNAP_DIR.glob("reader-*.json")]:
            p.unlink(missing_ok=True)
    db = mp.connect(a, explicit, loaded, recipes=True, ingredients=True)  # validates settings and table names
    con = open_db()
    started = now()
    run = current_run(con) + 1
    set_meta(con, "run", run)

    # ingredient table (small): replace it, and notice if it changed
    rows = [r for r in mp.table_rows(db, a.ingredient_table)
            if isinstance(r.get("ingredient_id"), str) and isinstance(r.get("name"), str) and r["name"].strip()]
    name_by_id = {r["ingredient_id"]: r["name"].strip() for r in rows}
    ing_hash = sha(*sorted(f"{k}:{v}" for k, v in name_by_id.items()))
    ingredients_changed = meta(con, "ingredients_hash") not in (None, ing_hash)
    con.execute("DELETE FROM ingredients")
    con.executemany("INSERT INTO ingredients VALUES(?, ?)", name_by_id.items())

    # full or incremental?
    # Some recipes have updated_at (my API sets it when it changes them), some don't (not touched since).
    # Incremental scans pick up every recipe whose updated_at moved past the cursor. Recipes without one are
    # re-checked by the periodic full scan, which also catches deletions and edits made outside the API.
    last_full = meta(con, "last_full_at")
    cursor = meta(con, "cursor")
    kinds = set(json.loads(meta(con, "updated_at_kinds", "[]")))
    iso_style = meta(con, "updated_at_iso_style", "z")
    reason = None
    if a.full:
        reason = "--full"
    elif not last_full:
        reason = "first sync"
    elif now() - datetime.fromisoformat(last_full) > timedelta(days=FULL_EVERY_DAYS):
        reason = f"last full scan over {FULL_EVERY_DAYS} days ago"
    elif ingredients_changed:
        reason = "ingredient table changed"
    elif not kinds:
        reason = "no recipe has updated_at yet"
    elif not cursor:
        reason = "no cursor yet"
    full = reason is not None

    from boto3.dynamodb.conditions import Attr
    kwargs = {"ProjectionExpression": "recipe_id, #u, #n, ingredients, #v, #r, updated_at",
              "ExpressionAttributeNames": {"#u": "url", "#n": "name", "#v": "visible", "#r": "remove"}}
    if full:
        kwargs["FilterExpression"] = Attr("visible").eq(True)
    else:
        kwargs["FilterExpression"] = incremental_filter(cursor, kinds, iso_style)

    new = changed = unchanged = hidden_now = scanned = 0
    kind_counts, styles = Counter(), Counter()
    for n, item in enumerate(parallel_scan(a.region, a.recipe_table, kwargs), 1):
        scanned += 1
        rid, url = item.get("recipe_id"), item.get("url")
        if not isinstance(rid, str):
            continue
        if not is_visible(item) or not (isinstance(url, str) and mp.URL_RE.match(url.strip())):
            if not full:  # an incremental scan sees recipes that were hidden since: drop them
                hidden_now += con.execute("DELETE FROM recipes WHERE recipe_id=?", (rid,)).rowcount
                con.execute("DELETE FROM results WHERE recipe_id=?", (rid,))
            continue
        url = url.strip()
        raw = item.get("ingredients") if isinstance(item.get("ingredients"), list) else []
        ids = [x for x in dict.fromkeys(v for v in raw if isinstance(v, str)) if x in name_by_id]
        db_names = [name_by_id[x] for x in ids]
        db_hash = sha(item.get("name") or "", url, *sorted(ids), *db_names)
        upd = item.get("updated_at")
        kind = updated_at_kind(upd)
        kind_counts[kind or "missing"] += 1
        if kind in ("iso", "iso_offset"):
            styles[iso_style_of(upd)] += 1
        prev = con.execute("SELECT db_hash FROM recipes WHERE recipe_id=?", (rid,)).fetchone()
        if prev is None:
            new += 1
        elif prev[0] != db_hash:
            changed += 1
        else:
            unchanged += 1
        con.execute(
            """INSERT INTO recipes(recipe_id, name, url, url_key, db_json, db_hash, updated_at, seen_run, changed_run)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(recipe_id) DO UPDATE SET name=excluded.name, url=excluded.url, url_key=excluded.url_key,
                 db_json=excluded.db_json, updated_at=excluded.updated_at, seen_run=excluded.seen_run,
                 changed_run=CASE WHEN recipes.db_hash=excluded.db_hash THEN recipes.changed_run ELSE excluded.changed_run END,
                 db_hash=excluded.db_hash""",
            (rid, item.get("name") or "", url, mp.normalize_url(url), dumps(db_names),
             db_hash, None if upd is None else str(upd), run, run))
        if n % 5000 == 0:
            con.commit()

    gone = 0
    if full:  # anything not returned by a full visible scan is hidden, removed or deleted
        gone = con.execute("DELETE FROM recipes WHERE seen_run IS NOT ?", (run,)).rowcount
        con.execute("DELETE FROM results WHERE recipe_id NOT IN (SELECT recipe_id FROM recipes)")
        set_meta(con, "last_full_at", started.isoformat())
        set_meta(con, "last_full_with_updated_at", scanned_visible_with(kind_counts))
        set_meta(con, "last_full_without_updated_at", kind_counts["missing"])
    # remember every format seen, so the next incremental filter covers all of them
    kinds |= {k for k in kind_counts if k != "missing"}
    set_meta(con, "updated_at_kinds", json.dumps(sorted(kinds)))
    if styles:
        set_meta(con, "updated_at_iso_style", styles.most_common(1)[0][0])
    set_meta(con, "cursor", (started - CURSOR_OVERLAP).isoformat())
    set_meta(con, "ingredients_hash", ing_hash)
    con.commit()

    visible = con.execute("SELECT COUNT(*) FROM recipes").fetchone()[0]
    print(json.dumps({
        "run": run,
        "scan": "full" if full else "incremental",
        "full_scan_reason": reason,
        "seconds": round((now() - started).total_seconds(), 1),
        "items_scanned": scanned,
        "visible_recipes": visible,
        "new": new,
        "changed": changed,
        "unchanged": unchanged,
        "no_longer_visible": gone + hidden_now,
        "updated_at": {
            "this_scan": {k: kind_counts[k] for k in ("iso", "iso_offset", "epoch_s", "epoch_ms", "missing") if kind_counts[k]},
            "with_updated_at": int(meta(con, "last_full_with_updated_at", "0")),
            "without_updated_at": int(meta(con, "last_full_without_updated_at", "0")),
            "formats": sorted(kinds),
            "next_full_scan_by": (datetime.fromisoformat(meta(con, "last_full_at")) + timedelta(days=FULL_EVERY_DAYS)).date().isoformat(),
        },
        "ingredient_names": len(name_by_id),
        "ingredients_changed": ingredients_changed,
        "pages_never_read": con.execute(
            """SELECT COUNT(*) FROM recipes r LEFT JOIN pages p ON p.recipe_id=r.recipe_id
               WHERE p.recipe_id IS NULL OR p.url_key != r.url_key""").fetchone()[0],
        "fresh": a.fresh,
    }))


# ---------- fetch: read pages by script ----------
LD_RE = re.compile(r"<script[^>]+type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>", re.I | re.S)


def clean_line(s):
    s = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(s)))
    return " ".join(s.split())[:300]


def recipe_nodes(obj):
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, list):
            stack.extend(o)
        elif isinstance(o, dict):
            t = o.get("@type")
            if any(isinstance(x, str) and x.lower() == "recipe" for x in (t if isinstance(t, list) else [t])):
                yield o
            for k in ("@graph", "mainEntity", "mainEntityOfPage", "itemListElement", "hasPart"):
                if k in o:
                    stack.append(o[k])


def extract_lines(page_html):
    """Ingredient lines from schema.org Recipe JSON-LD, or [] if the page has none."""
    for m in LD_RE.finditer(page_html):
        raw = re.sub(r"^\s*(<!--|<!\[CDATA\[)|(-->|\]\]>)\s*$", "", m.group(1).strip())
        try:
            data = json.loads(raw, strict=False)
        except ValueError:
            continue
        for node in recipe_nodes(data):
            ing = node.get("recipeIngredient") or node.get("ingredients")
            ing = [ing] if isinstance(ing, str) else ing
            if isinstance(ing, list):
                lines = [l for l in (clean_line(x) for x in ing if isinstance(x, str)) if l]
                if lines:
                    return lines[:MAX_LINES]
    return []


def public_host(host):
    """True if every address the host resolves to is public; None if it doesn't resolve."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return None
    return all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


_host_slots, _host_lock = {}, threading.Lock()


def host_slot(host):
    with _host_lock:
        return _host_slots.setdefault(host, threading.Semaphore(PER_HOST))


def fetch_page(url):
    """(status, lines, note). status: ok | needs_reader | gone."""
    host = (urlparse(url).hostname or "").lower()
    public = public_host(host)
    if public is None:
        return "gone", [], "host not found"
    if not public:
        return "gone", [], "private address (refused)"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"})
    with host_slot(host):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                final = urlparse(resp.geturl())
                if final.path.strip("/") == "" and urlparse(url).path.strip("/") != "":
                    return "gone", [], "redirected to the homepage"
                body = resp.read(MAX_PAGE_BYTES)
                charset = resp.headers.get_content_charset() or "utf-8"
        except urllib.error.HTTPError as e:
            return ("gone", [], f"http {e.code}") if e.code in (404, 410) else ("needs_reader", [], f"http {e.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return "needs_reader", [], f"{type(e).__name__}"
        finally:
            time.sleep(HOST_PAUSE)
    lines = extract_lines(body.decode(charset, errors="replace"))
    return ("ok", lines, "") if lines else ("needs_reader", [], "no structured ingredient list")


def save_page(con, rid, url_key, status, source, lines, run, note):
    lines_json = dumps([l if l.get("items") else {"line": l["line"]} for l in lines])
    con.execute(
        """INSERT INTO pages(recipe_id, url_key, status, source, lines_json, page_hash, run, read_on, note)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(recipe_id) DO UPDATE SET url_key=excluded.url_key, status=excluded.status,
             source=excluded.source, lines_json=excluded.lines_json, page_hash=excluded.page_hash,
             run=excluded.run, read_on=excluded.read_on, note=excluded.note""",
        (rid, url_key, status, source, lines_json, sha(lines_json), run, now().date().isoformat(), note))


def check_hidden_limit(n):
    if not 0 <= n <= MAX_HIDDEN:
        mp.fail(1, f"--hidden-limit must be between 0 and {MAX_HIDDEN}")


def cmd_fetch(a, explicit, loaded):
    if not 0 <= a.limit <= MAX_FETCH:
        mp.fail(1, f"--limit must be between 0 and {MAX_FETCH}")
    check_hidden_limit(a.hidden_limit)
    con = open_db()
    run = current_run(con)
    if not run:
        mp.fail(1, "run `snapshot.py sync` first")
    vis = con.execute(
        """SELECT r.recipe_id, r.url, r.url_key FROM recipes r LEFT JOIN pages p ON p.recipe_id=r.recipe_id
           WHERE p.recipe_id IS NULL OR p.url_key != r.url_key ORDER BY r.recipe_id LIMIT ?""", (a.limit,)).fetchall()
    hid = con.execute(
        """SELECT h.recipe_id, h.url, h.url_key FROM hidden h LEFT JOIN pages p ON p.recipe_id=h.recipe_id
           WHERE p.recipe_id IS NULL OR p.url_key != h.url_key ORDER BY h.recipe_id LIMIT ?""", (a.hidden_limit,)).fetchall()
    todo = hid + vis
    hidden_ids = {r[0] for r in hid}
    hidden_counts = Counter()
    started, counts, notes = time.monotonic(), Counter(), Counter()
    stop = threading.Event()

    def work(row):
        if stop.is_set():
            return row, None
        return row, fetch_page(row[1])

    done = 0
    with ThreadPoolExecutor(FETCH_WORKERS) as pool:
        futures = [pool.submit(work, row) for row in todo]
        for f in as_completed(futures):
            (rid, url, url_key), res = f.result()
            if res is None:
                continue
            status, lines, note = res
            save_page(con, rid, url_key, status, "script", [{"line": l} for l in lines], run, note)
            counts[status] += 1
            if rid in hidden_ids:
                hidden_counts[status] += 1
            if note:
                notes[note] += 1
            done += 1
            if done % 200 == 0:
                con.commit()
            if time.monotonic() - started > a.max_seconds:
                stop.set()
    con.commit()
    left = con.execute(
        """SELECT COUNT(*) FROM recipes r LEFT JOIN pages p ON p.recipe_id=r.recipe_id
           WHERE p.recipe_id IS NULL OR p.url_key != r.url_key""").fetchone()[0]
    print(json.dumps({
        "pages_tried": done,
        "ok": counts["ok"],
        "needs_reader": counts["needs_reader"],
        "gone": counts["gone"],
        "stopped_for_time": stop.is_set(),
        "seconds": round(time.monotonic() - started, 1),
        "pages_never_read_left": left,
        "hidden": {"tried": sum(hidden_counts.values()), **{k: hidden_counts[k] for k in ("ok", "needs_reader", "gone")},
                   "never_read_left": con.execute(
                       """SELECT COUNT(*) FROM hidden h LEFT JOIN pages p ON p.recipe_id=h.recipe_id
                          WHERE p.recipe_id IS NULL OR p.url_key != h.url_key""").fetchone()[0]},
        "notes": notes.most_common(8),
    }))


# ---------- todo: pages for the agents ----------
def cmd_todo(a, explicit, loaded):
    if not 0 <= a.limit <= MAX_TODO:
        mp.fail(1, f"--limit must be between 0 and {MAX_TODO}")
    check_hidden_limit(a.hidden_limit)
    con = open_db()
    for p in SNAP_DIR.glob("reader-*.json"):
        p.unlink()  # old readers' files never mix with this run's
    vis = con.execute(
        """SELECT r.recipe_id, r.name, r.url FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
           WHERE p.status='needs_reader' AND p.url_key=r.url_key ORDER BY r.recipe_id LIMIT ?""", (a.limit,)).fetchall()
    hid = con.execute(
        """SELECT h.recipe_id, h.name, h.url FROM pages p JOIN hidden h ON h.recipe_id=p.recipe_id
           WHERE p.status='needs_reader' AND p.url_key=h.url_key ORDER BY h.recipe_id LIMIT ?""", (a.hidden_limit,)).fetchall()
    rows = hid + vis
    hidden_now = len(hid)
    todo = [{"group": n // GROUP_SIZE + 1, "recipe_id": rid, "name": name, "url": url}
            for n, (rid, name, url) in enumerate(rows)]
    write_json(TODO_FILE, todo)
    print(json.dumps({
        "needs_reader_total": con.execute(
            """SELECT COUNT(*) FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
               WHERE p.status='needs_reader' AND p.url_key=r.url_key""").fetchone()[0],
        "hidden_needs_reader_total": con.execute(
            """SELECT COUNT(*) FROM pages p JOIN hidden h ON h.recipe_id=p.recipe_id
               WHERE p.status='needs_reader' AND p.url_key=h.url_key""").fetchone()[0],
        "this_run": len(todo),
        "this_run_hidden": hidden_now,
        "groups": todo[-1]["group"] if todo else 0,
        "todo_file": rel(TODO_FILE),
    }))


# ---------- build: compare ----------
class Matcher:
    """Page line -> ingredient names, with the same priorities as mapper.py, fast enough for millions of lines."""

    def __init__(self, rows, saved):
        self.index = mp.build_index(rows)
        self.by_toks = {e["toks"]: e for e in self.index}
        self.maxn = max((len(t) for t in self.by_toks), default=0)
        self.ids_to_name = {r["ingredient_id"]: r["name"] for r in rows}
        self.saved = saved
        self.cache = {}

    def word_match(self, toks):
        """Longest table names first, non-overlapping, each name once (like mapper.word_match, by lookup)."""
        key = tuple(toks)
        if key not in self.cache:
            used, found, seen = [False] * len(toks), [], set()
            for n in range(min(self.maxn, len(toks)), 0, -1):
                for i in range(len(toks) - n + 1):
                    e = self.by_toks.get(tuple(toks[i:i + n]))
                    if e and e["id"] not in seen and not any(used[i:i + n]):
                        used[i:i + n] = [True] * n
                        seen.add(e["id"])
                        found.append((i, e["name"]))
            self.cache[key] = [nm for _, nm in sorted(found)]
        return self.cache[key]

    def line(self, line, picks):
        """(names, source), or None for a section heading."""
        key = mp.line_key(line)
        if not key:
            return None
        entry = self.saved.get(key)
        saved_names = [self.ids_to_name[i] for i in (entry or {}).get("ids", []) if i in self.ids_to_name]
        if entry and entry.get("source") == "you":
            return saved_names, "your fix"          # your fix always wins, including "--none" (no ingredient)
        if picks:
            names = [e["name"] for e in mp.resolve_names(picks, self.index)[0]]
            if names:
                return names, "reader"
        if entry and entry.get("source") == "rule":
            return saved_names, "rule"              # an approved mapping rule, including "no ingredient"
        if saved_names:
            return saved_names, "mapper"
        names = self.word_match(mp.tokens(line))
        return (names, "script") if names else ([], "none")

    def with_rules(self, entries):
        """The same matcher with extra mapper entries on top (to try rules out without saving them)."""
        m = copy.copy(self)
        m.saved = ChainMap(entries, self.saved)
        return m


def take_in_readers(con, groups, run):
    todo = json.loads(TODO_FILE.read_text()) if TODO_FILE.is_file() else []
    allowed = {}
    for t in todo:
        allowed.setdefault(t["group"], {})[mp.normalize_url(t["url"])] = t["recipe_id"]
    url_key = {t["recipe_id"]: mp.normalize_url(t["url"]) for t in todo}
    read = failed = 0
    problems = []
    for g in range(1, groups + 1):
        p = SNAP_DIR / f"reader-{g}.json"
        try:
            data = json.loads(p.read_text())
        except FileNotFoundError:
            problems.append(f"{p.name} missing")
            continue
        except (OSError, ValueError) as e:
            problems.append(f"{p.name} unreadable: {e}")
            continue
        if not isinstance(data, dict) or not isinstance(data.get("recipes"), list):
            problems.append(f"{p.name}: expected {{\"recipes\": [...], \"failed\": [...]}}")
            continue
        for rec in data["recipes"]:
            rid = allowed.get(g, {}).get(mp.normalize_url(rec.get("url"))) if isinstance(rec, dict) else None
            if rid is None:
                problems.append(f"{p.name}: skipped a recipe that wasn't in its group")
                continue
            try:
                lines = mp.clean_batch((rec.get("ingredients") or [])[:MAX_LINES])
            except ValueError as e:
                problems.append(f"{p.name}: {rec.get('url')}: {e}")
                continue
            save_page(con, rid, url_key[rid], "ok", "reader", [{"line": l, "items": i} for l, i in lines], run, "")
            read += 1
        for url in data.get("failed", []) if isinstance(data.get("failed"), list) else []:
            rid = allowed.get(g, {}).get(mp.normalize_url(url)) if isinstance(url, str) else None
            if rid:
                save_page(con, rid, url_key[rid], "unreadable", "reader", [], run, "the agent couldn't read it")
                failed += 1
    con.commit()
    return read, failed, problems


COMPARE_VERSION = "2"   # bump when compare() changes, so every saved result is compared again
SETTLED = ("your fix", "rule")   # these sources may say "no ingredient" on purpose


def compare(db_names, lines, matcher):
    site, found, unmapped, settled_none = [], {}, [], 0
    for l in lines:
        res = matcher.line(l["line"], l.get("items") or [])
        if res is None:
            continue
        names, source = res
        site.append({"line": l["line"], "ingredients": names, "source": source})
        if not names:
            if source in SETTLED:
                settled_none += 1           # decided: not an ingredient in my table; not a gap
            else:
                unmapped.append(l["line"])
        for nm in names:
            found.setdefault(nm.lower(), (nm, []))[1].append(l["line"])
    db = {n.lower(): n for n in db_names}
    on_site_only = [{"ingredient": found[k][0], "lines": found[k][1]} for k in found if k not in db]
    db_only = [db[k] for k in db if k not in found]
    mapped = sum(bool(s["ingredients"]) for s in site)
    counted = len(site) - settled_none
    status = "db_empty" if not db_names else ("differs" if on_site_only or db_only else "match")
    return status, site, on_site_only, db_only, unmapped, (round(mapped / counted, 2) if counted else (1.0 if site else 0.0))


def author_lines(lines_json):
    return [l["line"] for l in json.loads(lines_json) if mp.line_key(l["line"])]


def save_results(con, batch):
    con.executemany(
        """INSERT INTO results(recipe_id, basis, status, diff_count, coverage, site_json, on_site_only_json,
                               db_only_json, unmapped_json, run)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(recipe_id) DO UPDATE SET basis=excluded.basis, status=excluded.status,
             diff_count=excluded.diff_count, coverage=excluded.coverage, site_json=excluded.site_json,
             on_site_only_json=excluded.on_site_only_json, db_only_json=excluded.db_only_json,
             unmapped_json=excluded.unmapped_json, run=excluded.run""", batch)


def cmd_build(a, explicit, loaded):
    if not 0 <= a.groups <= MAX_TODO // GROUP_SIZE:
        mp.fail(1, f"--groups must be between 0 and {MAX_TODO // GROUP_SIZE}")
    con = open_db()
    run = current_run(con)
    if not run:
        mp.fail(1, "run `snapshot.py sync` first")
    read_now, failed_now, problems = take_in_readers(con, a.groups, run)

    rows = [{"ingredient_id": i, "name": n} for i, n in con.execute("SELECT ingredient_id, name FROM ingredients")]
    mapper_bytes = Path(mp.MAPPER_FILE).read_bytes() if Path(mp.MAPPER_FILE).is_file() else b""
    rules = sha(COMPARE_VERSION, meta(con, "ingredients_hash", ""), hashlib.sha1(mapper_bytes).hexdigest())
    matcher = Matcher(rows, mp.load_mapper())

    con.execute("""DELETE FROM results WHERE recipe_id NOT IN
                   (SELECT p.recipe_id FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
                    WHERE p.status='ok' AND p.url_key=r.url_key)""")
    compared, batch = 0, []
    cur = con.cursor().execute("""SELECT r.recipe_id, r.db_json, r.db_hash, p.lines_json, p.page_hash, s.basis
                                  FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
                                  LEFT JOIN results s ON s.recipe_id=p.recipe_id
                                  WHERE p.status='ok' AND p.url_key=r.url_key""")
    for rid, db_json, db_hash, lines_json, page_hash, old_basis in cur.fetchall():
        basis = sha(db_hash, page_hash, rules)
        if basis == old_basis:
            continue  # nothing about this recipe changed since it was last compared
        status, site, on_site_only, db_only, unmapped, coverage = compare(json.loads(db_json), json.loads(lines_json), matcher)
        batch.append((rid, basis, status, len(on_site_only) + len(db_only), coverage, None,
                      dumps([{"ingredient": x["ingredient"], "lines": x["lines"][:3]} for x in on_site_only]),
                      dumps(db_only), dumps(unmapped), run))
        if len(batch) >= 2000:
            compared += len(batch)
            save_results(con, batch)
            batch = []
    compared += len(batch)
    save_results(con, batch)
    con.commit()

    # this run's pages, in the simple shape
    write_json(THIS_RUN_FILE, [
        {"recipe": name or url, "author_ingredients": author_lines(lines_json),
         "food_recipe_finder_ingredients": json.loads(db_json)}
        for name, url, lines_json, db_json in con.execute(
            """SELECT r.name, r.url, p.lines_json, r.db_json FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
               WHERE p.status='ok' AND p.run=? AND p.url_key=r.url_key ORDER BY lower(r.name)""", (run,))])

    summary = build_summary(con, run, read_now, failed_now, compared, problems)
    write_report(con, summary)
    print(json.dumps(summary, ensure_ascii=False))


def build_summary(con, run, read_now, failed_now, compared, problems):
    def one(sql, *p):
        return con.execute(sql, p).fetchone()[0]
    pages = dict(con.execute("""SELECT p.status, COUNT(*) FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
                                WHERE p.url_key=r.url_key GROUP BY p.status""").fetchall())
    run_pages = dict(con.execute("""SELECT p.status, COUNT(*) FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
                                    WHERE p.run=? AND p.source='script' GROUP BY p.status""", (run,)).fetchall())
    status = dict(con.execute("SELECT status, COUNT(*) FROM results GROUP BY status").fetchall())
    on_site, in_db, unmapped = Counter(), Counter(), Counter()
    for a, b, c in con.execute("SELECT on_site_only_json, db_only_json, unmapped_json FROM results"):
        on_site.update(x["ingredient"] for x in json.loads(a))
        in_db.update(json.loads(b))
        unmapped.update(mp.line_key(l) for l in json.loads(c))
    visible = one("SELECT COUNT(*) FROM recipes")
    return {
        "run": run,
        "visible_recipes": visible,
        "pages": {"ok": pages.get("ok", 0), "needs_reader": pages.get("needs_reader", 0),
                  "unreadable": pages.get("unreadable", 0), "gone": pages.get("gone", 0),
                  "never_read": visible - sum(pages.values())},
        "this_run": {"read_by_script": run_pages.get("ok", 0), "read_by_agents": read_now,
                     "agents_failed": failed_now, "script_needs_reader": run_pages.get("needs_reader", 0),
                     "script_gone": run_pages.get("gone", 0), "recipes_compared": compared},
        "status": {k: status.get(k, 0) for k in ("match", "differs", "db_empty")},
        "avg_coverage": round(one("SELECT AVG(coverage) FROM results") or 0, 2),
        "top_on_site_not_in_db": on_site.most_common(15),
        "top_in_db_not_on_site": in_db.most_common(15),
        "top_unmapped_lines": unmapped.most_common(15),
        "problems": problems[:20],
        "this_run_file": rel(THIS_RUN_FILE),
        "report_file": rel(REPORT_FILE),
    }


def write_report(con, s):
    def esc(t):
        return (t or "").replace("|", "\\|")
    L = [f"# Ingredient snapshot (run {s['run']}, {now().date().isoformat()})", "",
         f"Visible recipes: **{s['visible_recipes']}**", "", "| Pages | Recipes |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in s["pages"].items()]
    L += ["", "| Comparison | Recipes |", "|---|---|"] + [f"| {k} | {v} |" for k, v in s["status"].items()]
    for title, key in [("On the page but not in my data (most common)", "top_on_site_not_in_db"),
                       ("In my data but not on the page (most common)", "top_in_db_not_on_site"),
                       ("Page lines with no ingredient in my table (most common)", "top_unmapped_lines")]:
        L += ["", f"## {title}", ""] + ([f"- {n} ({c})" for n, c in s[key]] or ["- none"])
    L += ["", f"## Recipes that differ most (top {REPORT_ROWS}; all of them: `snapshot.py export --status differs`)", "",
          "| Recipe | Status | On page, not in data | In data, not on page | Coverage |", "|---|---|---|---|---|"]
    for name, url, st, on_site, db_only, cov in con.execute(
            """SELECT r.name, r.url, s.status, s.on_site_only_json, s.db_only_json, s.coverage
               FROM results s JOIN recipes r ON r.recipe_id=s.recipe_id
               WHERE s.status IN ('differs', 'db_empty') ORDER BY s.diff_count DESC, r.name LIMIT ?""", (REPORT_ROWS,)):
        L.append(f"| [{esc(name or url)}]({url}) | {st} | {esc(', '.join(x['ingredient'] for x in json.loads(on_site))) or '-'} | "
                 f"{esc(', '.join(json.loads(db_only))) or '-'} | {int(cov * 100)}% |")
    REPORT_FILE.write_text("\n".join(L) + "\n")


# ---------- export ----------
def cmd_export(a, explicit, loaded):
    con = open_db()
    where, params = ("WHERE s.status=?", (a.status,)) if a.status else ("", ())
    n = 0
    with open(EXPORT_FILE, "w") as f:  # one JSON object per line: streams, so it works at any size
        for name, url, lines_json, db_json in con.execute(
                f"""SELECT r.name, r.url, p.lines_json, r.db_json FROM results s
                    JOIN recipes r ON r.recipe_id=s.recipe_id JOIN pages p ON p.recipe_id=s.recipe_id {where}
                    ORDER BY lower(r.name)""", params):
            f.write(json.dumps({"recipe": name or url, "author_ingredients": author_lines(lines_json),
                                "food_recipe_finder_ingredients": json.loads(db_json)}, ensure_ascii=False) + "\n")
            n += 1
    print(json.dumps({"exported": n, "status": a.status, "file": rel(EXPORT_FILE)}))


# ---------- fill: ingredients for hidden recipes that have none (step 4 of /ingredient-workflow) ----------
FILL_PLAN_FILE = SNAP_DIR / "fill_plan.json"
FILL_MIN_COVERAGE = 0.5   # like filler.py: save only if at least half the lines map to an ingredient
FILL_WORKERS = 16


def is_fill_target(item):
    """Hidden (visible missing or false), not removed, no ingredients: the same test the database
    re-checks when saving, so a recipe with visible="true" or remove set is never a target."""
    return item.get("visible") in (None, False) and item.get("remove") in (None, False) and not item.get("ingredients")


def cmd_fill_sync(a, explicit, loaded):
    """List hidden recipes with no ingredients (a full, parallel scan; read-only)."""
    mp.connect(a, explicit, loaded, recipes=True)
    con = open_db()
    run = current_run(con)
    if not run:
        mp.fail(1, "run `snapshot.py sync` first")
    from boto3.dynamodb.conditions import Attr
    kwargs = {"ProjectionExpression": "recipe_id, #u, #n, ingredients, #v, #r",
              "ExpressionAttributeNames": {"#u": "url", "#n": "name", "#v": "visible", "#r": "remove"},
              "FilterExpression": (Attr("visible").not_exists() | Attr("visible").eq(False)) &
                                  (Attr("remove").not_exists() | Attr("remove").eq(False))}
    started, new, seen, bad_url = now(), 0, 0, 0
    for n, item in enumerate(parallel_scan(a.region, a.recipe_table, kwargs), 1):
        rid, url = item.get("recipe_id"), item.get("url")
        if not isinstance(rid, str) or not is_fill_target(item):
            continue
        if not (isinstance(url, str) and mp.URL_RE.match(url.strip())):
            bad_url += 1
            continue
        url = url.strip()
        seen += 1
        new += con.execute("SELECT 1 FROM hidden WHERE recipe_id=?", (rid,)).fetchone() is None
        con.execute("""INSERT INTO hidden(recipe_id, name, url, url_key, seen_run) VALUES(?, ?, ?, ?, ?)
                       ON CONFLICT(recipe_id) DO UPDATE SET name=excluded.name, url=excluded.url,
                         url_key=excluded.url_key, seen_run=excluded.seen_run""",
                    (rid, item.get("name") or "", url, mp.normalize_url(url), run))
        if n % 5000 == 0:
            con.commit()
    gone = con.execute("DELETE FROM hidden WHERE seen_run IS NOT ?", (run,)).rowcount  # filled, shown, removed, deleted
    con.commit()
    pages = dict(con.execute("""SELECT p.status, COUNT(*) FROM pages p JOIN hidden h ON h.recipe_id=p.recipe_id
                                WHERE p.url_key=h.url_key GROUP BY p.status""").fetchall())
    print(json.dumps({"hidden_without_ingredients": seen, "new": new, "no_longer_waiting": gone,
                      "no_usable_url": bad_url,
                      "pages": {"ok": pages.get("ok", 0), "needs_reader": pages.get("needs_reader", 0),
                                "unreadable": pages.get("unreadable", 0), "gone": pages.get("gone", 0),
                                "never_read": seen - sum(pages.values())},
                      "seconds": round((now() - started).total_seconds(), 1)}))


def fill_plan_hash(ready):
    return hashlib.sha1(dumps([[r["n"], r["recipe_id"], r["ingredient_ids"]] for r in ready]).encode()).hexdigest()


def cmd_fill_plan(a, explicit, loaded):
    """Map every hidden recipe's author ingredients (pages read by script or reader) to my ingredients with
    the same matcher as the snapshot: my fixes, the reader's picks, the approved mapping rules, the mapper,
    then the word match. Writes fill_plan.json; nothing is saved to the database."""
    check_hidden_limit(a.limit)
    con = open_db()
    matcher = base_matcher(con)
    id_of = {v: k for k, v in matcher.ids_to_name.items()}
    id_of.update({e["name"]: e["id"] for e in matcher.index})
    waiting = con.execute("SELECT COUNT(*) FROM hidden").fetchone()[0]
    page_status = dict(con.execute("""SELECT p.status, COUNT(*) FROM pages p JOIN hidden h ON h.recipe_id=p.recipe_id
                                      WHERE p.url_key=h.url_key GROUP BY p.status""").fetchall())
    ready, low, unmapped_all = [], [], Counter()
    for rid, name, url, lines_json in con.execute(
            """SELECT h.recipe_id, h.name, h.url, p.lines_json FROM hidden h JOIN pages p ON p.recipe_id=h.recipe_id
               WHERE p.status='ok' AND p.url_key=h.url_key ORDER BY h.recipe_id"""):
        lines = json.loads(lines_json)
        names, ids, unmapped, counted, mapped = [], [], [], 0, 0
        for l in lines:
            res = matcher.line(l["line"], l.get("items") or [])
            if res is None:
                continue
            got, source = res
            if not got:
                if source not in SETTLED:
                    counted += 1
                    unmapped.append(l["line"])
                continue
            counted += 1
            mapped += 1
            for nm in got:
                i = id_of.get(nm)
                if i and i not in ids:
                    ids.append(i)
                    names.append(nm)
        coverage = round(mapped / counted, 2) if counted else 0.0
        row = {"recipe_id": rid, "recipe": name or url, "url": url,
               "author_ingredients": author_lines(lines_json), "food_recipe_finder_ingredients": names,
               "ingredient_ids": ids, "coverage": coverage, "unmapped_lines": unmapped}
        unmapped_all.update({mp.line_key(x) for x in unmapped})
        if ids and coverage >= FILL_MIN_COVERAGE:
            ready.append(row)
        else:
            low.append(row)
    ready_total = len(ready)
    ready = ready[:a.limit]   # at most `count` recipes per run; the rest wait for the next run
    for n, r in enumerate(ready, 1):
        r["n"] = n
        r["status"] = "ready"
    plan = {"created_at": now().isoformat(timespec="seconds"), "applied_at": None,
            "min_coverage": FILL_MIN_COVERAGE, "plan_hash": fill_plan_hash(ready),
            "ready": ready, "not_ready": sorted(low, key=lambda r: -r["coverage"])}
    write_json(FILL_PLAN_FILE, plan)
    print(json.dumps({
        "hidden_without_ingredients": waiting,
        "pages": {"ok": page_status.get("ok", 0), "needs_reader": page_status.get("needs_reader", 0),
                  "unreadable": page_status.get("unreadable", 0), "gone": page_status.get("gone", 0),
                  "never_read": waiting - sum(page_status.values())},
        "ready": len(ready), "ready_waiting_for_next_run": ready_total - len(ready), "below_min_coverage": sum(1 for r in low if r["ingredient_ids"]),
        "nothing_matched": sum(1 for r in low if not r["ingredient_ids"]),
        "avg_coverage_ready": round(sum(r["coverage"] for r in ready) / len(ready), 2) if ready else 0.0,
        "top_unmapped_lines": unmapped_all.most_common(10),
        "plan_file": rel(FILL_PLAN_FILE)}, ensure_ascii=False))


def cmd_fill_apply(a, explicit, loaded):
    """Save fill_plan.json's ingredients on its ready hidden recipes (minus --skip N …). Each write is
    conditional, re-checked by the database at that moment: the recipe exists, is still hidden, isn't
    removed, and still has no ingredients. It sets only `ingredients` and `updated_at`."""
    if not a.yes:
        mp.fail(1, "pass --yes (only after I approved the plan)")
    try:
        plan = json.loads(FILL_PLAN_FILE.read_text())
    except (OSError, ValueError):
        mp.fail(1, "run `snapshot.py fill-plan` first")
    if plan.get("applied_at"):
        mp.fail(1, f"this plan was already applied at {plan['applied_at']}; run `snapshot.py fill-plan` again")
    if fill_plan_hash(plan["ready"]) != plan.get("plan_hash"):
        mp.fail(1, "fill_plan.json was changed after it was made: run `snapshot.py fill-plan` again")
    numbers = {r["n"] for r in plan["ready"]}
    bad = [n for n in a.skip if n not in numbers]
    if bad:
        mp.fail(1, f"no recipe numbered {', '.join(map(str, bad))} in the plan")
    con = open_db()
    valid_ids = {i for (i,) in con.execute("SELECT ingredient_id FROM ingredients")}
    mp.connect(a, explicit, loaded, recipes=True)
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
    cfg = Config(retries={"mode": "adaptive", "max_attempts": 10})
    check = boto3.session.Session().resource("dynamodb", region_name=a.region, config=cfg).Table(a.recipe_table)
    try:
        keys = [k["AttributeName"] for k in check.key_schema]
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("AccessDeniedException", "AccessDenied"):
            raise
        keys = None
        print("warning: no permission to DescribeTable; skipping the key check", file=sys.stderr)
    if keys is not None and keys != ["recipe_id"]:
        mp.fail(2, f"table is keyed on {keys}, expected ['recipe_id']")

    local = threading.local()

    def fill_one(r):
        if not hasattr(local, "table"):
            local.table = boto3.session.Session().resource("dynamodb", region_name=a.region, config=cfg).Table(a.recipe_table)
        try:
            resp = local.table.update_item(
                Key={"recipe_id": r["recipe_id"]},
                UpdateExpression="SET #i = :ids, updated_at = :t",
                ConditionExpression=("attribute_exists(recipe_id) AND (attribute_not_exists(#v) OR #v = :no) "
                                     "AND (attribute_not_exists(#r) OR #r = :no) "
                                     "AND (attribute_not_exists(#i) OR #i = :empty)"),
                ExpressionAttributeNames={"#i": "ingredients", "#v": "visible", "#r": "remove"},
                ExpressionAttributeValues={":ids": r["ingredient_ids"], ":t": utc_now_iso(), ":no": False, ":empty": []},
                ReturnValues="ALL_NEW",
            )
            saved = resp.get("Attributes", {})
            ok = saved.get("ingredients") == r["ingredient_ids"] and not saved.get("visible")
            return r, "filled" if ok else "filled_not_verified"
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return r, "changed_meanwhile"
            raise

    todo, counts = [], Counter()
    for r in plan["ready"]:
        if r["status"] != "ready":
            continue
        if r["n"] in a.skip:
            r["status"] = "skipped"
            counts["skipped"] += 1
        elif not set(r["ingredient_ids"]) <= valid_ids:
            r["status"] = "refused: an ingredient is no longer in my table"
            counts["refused"] += 1
        else:
            todo.append(r)
    started, out_of_time = time.monotonic(), False
    with ThreadPoolExecutor(FILL_WORKERS) as pool:
        it, pending = iter(todo), set()
        while True:
            while len(pending) < FILL_WORKERS * 4 and not out_of_time:
                if time.monotonic() - started > a.max_seconds:
                    out_of_time = True
                    break
                r = next(it, None)
                if r is None:
                    break
                pending.add(pool.submit(fill_one, r))
            if not pending:
                break
            fut = next(as_completed(pending))
            pending.discard(fut)
            r, outcome = fut.result()   # a real error (permissions, …) stops the run
            r["status"] = outcome
            counts[outcome] += 1
            if outcome in ("filled", "filled_not_verified", "changed_meanwhile"):
                con.execute("DELETE FROM hidden WHERE recipe_id=?", (r["recipe_id"],))
    con.commit()
    left = sum(1 for r in plan["ready"] if r["status"] == "ready")
    if not left:
        plan["applied_at"] = now().isoformat(timespec="seconds")
    write_json(FILL_PLAN_FILE, plan)
    save_history("fill-apply", [FILL_PLAN_FILE])
    print(json.dumps({"filled": counts["filled"], "filled_not_verified": counts["filled_not_verified"],
                      "changed_meanwhile": counts["changed_meanwhile"], "skipped": counts["skipped"],
                      "refused": counts["refused"], "left": left, "stopped_for_time": out_of_time,
                      "seconds": round(time.monotonic() - started, 1), "plan_file": rel(FILL_PLAN_FILE)}))


def save_history(what, files):
    """A dated copy of these files in data/history/ (see scripts/history.py)."""
    import history
    return history.archive("ingredients", what, files=[str(f) for f in files], data_dir=SNAP_DIR.parent.parent)


def cmd_fill_undo(a, explicit, loaded):
    """Take back what fill-apply saved (fill_plan.json, or --plan from data/history): remove `ingredients`
    from each recipe it filled, only if that recipe is still hidden and still has exactly those ingredients
    (so anything I edited since is left alone). --dry-run shows it; --yes (only after I approve) does it."""
    if a.dry_run == a.yes:
        mp.fail(1, "pass exactly one of --dry-run or --yes")
    path = Path(a.plan) if a.plan else FILL_PLAN_FILE
    try:
        plan = json.loads(path.read_text())
    except (OSError, ValueError):
        mp.fail(1, f"{path} is missing or unreadable")
    if plan.get("undone_at"):
        mp.fail(1, f"that fill was already undone at {plan['undone_at']}")
    rows = [{"n": r["n"], "recipe_id": r["recipe_id"], "ingredient_ids": r["ingredient_ids"]}
            for r in plan.get("ready", []) if r.get("status") in ("filled", "filled_not_verified")]
    if not rows:
        mp.fail(1, "that plan filled no recipes, so there is nothing to undo")
    digest = hashlib.sha1(dumps(rows).encode()).hexdigest()
    if a.dry_run:
        plan["undo_hash"] = digest
        write_json(path, plan)
        print(json.dumps({"dry_run": True, "recipes": len(rows), "preview": rows[:40], "plan_file": str(path)}))
        return
    if plan.get("undo_hash") != digest:
        mp.fail(1, "run `snapshot.py fill-undo --dry-run` first and approve it (or the file changed)")
    mp.connect(a, explicit, loaded, recipes=True)
    import boto3
    from botocore.exceptions import ClientError
    table = boto3.resource("dynamodb", region_name=a.region).Table(a.recipe_table)
    if [k["AttributeName"] for k in table.key_schema] != ["recipe_id"]:
        mp.fail(2, "table is not keyed on recipe_id")
    counts, left_alone = Counter(), []
    for r in rows:
        if r["n"] in a.skip:
            counts["skipped"] += 1
            continue
        try:
            table.update_item(Key={"recipe_id": r["recipe_id"]}, UpdateExpression="REMOVE #i SET updated_at = :t",
                              ConditionExpression="attribute_exists(recipe_id) AND #i = :ids AND (attribute_not_exists(#v) OR #v = :no)",
                              ExpressionAttributeNames={"#i": "ingredients", "#v": "visible"},
                              ExpressionAttributeValues={":ids": r["ingredient_ids"], ":no": False, ":t": utc_now_iso()})
            counts["undone"] += 1
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            counts["changed_since"] += 1
            left_alone.append(r["recipe_id"])
    plan["undone_at"] = now().isoformat(timespec="seconds")
    plan["undo_result"] = dict(counts)
    write_json(path, plan)
    save_history("fill-undo", [path])
    print(json.dumps({"dry_run": False, **{k: counts[k] for k in ("undone", "changed_since", "skipped")}, "left_alone_changed_since": left_alone[:40]}))


# ---------- stamp: add updated_at where it's missing (step 1 of /ingredient-workflow, after sync) ----------
STAMP_WORKERS = 16


def utc_now_iso():
    """Same format as insert_recipes.py: 2026-12-17T18:04:00Z."""
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_stamp(a, explicit, loaded):
    """Set updated_at on visible recipes that don't have one. The list comes from the snapshot (the last full
    scan sees every recipe without one); each write is conditional, so it only lands if the recipe still
    exists and still has no updated_at: it never overwrites a timestamp, never creates an item, and never
    touches any other attribute."""
    if a.dry_run == a.yes:
        mp.fail(1, "pass exactly one of --dry-run or --yes")
    con = open_db()
    if not meta(con, "run"):
        mp.fail(1, "run `snapshot.py sync` first")
    missing = [rid for (rid,) in con.execute("SELECT recipe_id FROM recipes WHERE updated_at IS NULL ORDER BY recipe_id")]
    base = {"missing": len(missing), "last_full_scan": meta(con, "last_full_at"),
            "format": "ISO 8601 UTC, e.g. " + utc_now_iso()}
    if a.dry_run or not missing:
        print(json.dumps({**base, "dry_run": a.dry_run, "stamped": 0}))
        return

    mp.connect(a, explicit, loaded, recipes=True)  # validates region and table name
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
    cfg = Config(retries={"mode": "adaptive", "max_attempts": 10})
    check = boto3.session.Session().resource("dynamodb", region_name=a.region, config=cfg).Table(a.recipe_table)
    try:
        keys = [k["AttributeName"] for k in check.key_schema]
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("AccessDeniedException", "AccessDenied"):
            raise
        keys = None
        print("warning: no permission to DescribeTable; skipping the key check", file=sys.stderr)
    if keys is not None and keys != ["recipe_id"]:
        mp.fail(2, f"table is keyed on {keys}, expected ['recipe_id']")

    local = threading.local()

    def stamp_one(rid):
        if not hasattr(local, "table"):
            local.table = boto3.session.Session().resource("dynamodb", region_name=a.region, config=cfg).Table(a.recipe_table)
        ts = utc_now_iso()
        try:
            local.table.update_item(
                Key={"recipe_id": rid},
                UpdateExpression="SET updated_at = :t",
                ConditionExpression="attribute_exists(recipe_id) AND attribute_not_exists(updated_at)",
                ExpressionAttributeValues={":t": ts},
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
            return rid, "stamped", ts
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                old = e.response.get("Item") or {}
                if old:
                    return rid, "already_had_one", str(old.get("updated_at", ""))
                return rid, "gone", None
            raise

    started, counts, sample, stopped, out_of_time = time.monotonic(), Counter(), None, False, False
    with ThreadPoolExecutor(STAMP_WORKERS) as pool:
        it = iter(missing)
        pending = set()
        while True:
            while len(pending) < STAMP_WORKERS * 4 and not stopped:
                if time.monotonic() - started > a.max_seconds:
                    stopped = out_of_time = True
                    break
                rid = next(it, None)
                if rid is None:
                    stopped = True
                    break
                pending.add(pool.submit(stamp_one, rid))
            if not pending:
                break
            fut = next(as_completed(pending))
            pending.discard(fut)
            rid, outcome, ts = fut.result()   # a real error (permissions, …) stops the run
            counts[outcome] += 1
            if outcome == "stamped":
                sample = sample or ts
                con.execute("UPDATE recipes SET updated_at=? WHERE recipe_id=?", (ts, rid))
            elif outcome == "already_had_one":
                con.execute("UPDATE recipes SET updated_at=? WHERE recipe_id=?", (ts, rid))  # the value it has
            if sum(counts.values()) % 1000 == 0:
                con.commit()
    if counts["stamped"]:
        kinds = set(json.loads(meta(con, "updated_at_kinds", "[]"))) | {"iso"}
        set_meta(con, "updated_at_kinds", json.dumps(sorted(kinds)))
        set_meta(con, "last_full_without_updated_at", max(int(meta(con, "last_full_without_updated_at", "0")) - counts["stamped"], 0))
        set_meta(con, "last_full_with_updated_at", int(meta(con, "last_full_with_updated_at", "0")) + counts["stamped"])
    con.commit()
    left = len(missing) - sum(counts.values())   # not tried yet (only when stopped for time)
    print(json.dumps({**base, "dry_run": False, "stamped": counts["stamped"], "already_had_one": counts["already_had_one"],
                      "gone": counts["gone"], "example_value": sample, "left": left,
                      "stopped_for_time": out_of_time, "seconds": round(time.monotonic() - started, 1)}))


# ---------- mapping rules (step 3 of /ingredient-workflow) ----------
RULES_INPUT_FILE = SNAP_DIR / "rules_input.json"        # every candidate, with its group (script)
RULES_FINAL_FILE = SNAP_DIR / "rules_final.json"        # the final rules: every group merged, validated, numbered,
                                                        # with their effect; what rules-apply saves (script)
RULE_GROUP_SIZE = 150   # candidates per ingredient-rule-maker agent


def rules_input_file(k):
    return SNAP_DIR / f"rules_input-{k}.json"      # group K's candidates, read by rule maker K


def rules_proposed_file(k):
    return SNAP_DIR / f"rules_proposed-{k}.json"   # rule maker K's proposals


def proposals_hash(groups):
    h = hashlib.sha1()
    for k in range(1, groups + 1):
        f = rules_proposed_file(k)
        h.update(f"{k}:".encode() + (f.read_bytes() if f.is_file() else b"<missing>") + b"\n")
    return h.hexdigest()

LOCKED_SOURCES = ("you", "known")  # rules never replace your own fixes or the visible recipes' own names


def base_matcher(con):
    rows = [{"ingredient_id": i, "name": n} for i, n in con.execute("SELECT ingredient_id, name FROM ingredients")]
    if not rows:
        mp.fail(1, "run `snapshot.py sync` first")
    return Matcher(rows, mp.load_mapper())


def cmd_rules_input(a, explicit, loaded):
    """Every page line in the snapshot that maps to nothing, or to an ingredient the recipe doesn't have in
    my data, with what my data has instead in those same recipes, plus every saved rule whose line is on a
    page read in this run (problem "review_rule", to keep or update); ranked, then split into groups of
    RULE_GROUP_SIZE, one per rule-maker agent."""
    con = open_db()
    matcher = base_matcher(con)
    support, kind, samples, instead = Counter(), {}, {}, {}
    for on_site_json, db_only_json, unmapped_json in con.execute(
            "SELECT on_site_only_json, db_only_json, unmapped_json FROM results"):
        db_only, seen = json.loads(db_only_json), set()
        lines = [(l, "unmapped") for l in json.loads(unmapped_json)]
        lines += [(l, "not_in_my_data") for x in json.loads(on_site_json) for l in x["lines"]]
        for line, why in lines:
            k = mp.line_key(line)
            if not k or k in seen:
                continue
            seen.add(k)
            entry = matcher.saved.get(k)
            if entry and entry.get("source") in LOCKED_SOURCES:
                continue
            support[k] += 1
            kind.setdefault(k, why)
            s = samples.setdefault(k, [])
            if len(s) < 3 and line not in s:
                s.append(line)
            instead.setdefault(k, Counter()).update(db_only)
    hidden_support = Counter()
    for (lines_json,) in con.execute(
            """SELECT p.lines_json FROM pages p JOIN hidden h ON h.recipe_id=p.recipe_id
               WHERE p.status='ok' AND p.url_key=h.url_key"""):
        seen = set()
        for l in json.loads(lines_json):
            res = matcher.line(l["line"], l.get("items") or [])
            if res is None or res[0] or res[1] in SETTLED:
                continue
            k = mp.line_key(l["line"])
            if k in seen:
                continue
            seen.add(k)
            entry = matcher.saved.get(k)
            if entry and entry.get("source") in LOCKED_SOURCES:
                continue
            support[k] += 1
            hidden_support[k] += 1
            kind.setdefault(k, "unmapped")
            s = samples.setdefault(k, [])
            if len(s) < 3 and l["line"] not in s:
                s.append(l["line"])
            instead.setdefault(k, Counter())
    # saved rules whose line is on a page read in this run (step 2): sent back to the rule makers to keep or update
    rule_keys = {k for k, e in matcher.saved.items() if e.get("source") == "rule"} - set(support)
    review, run = set(), current_run(con)
    if rule_keys and run:
        for (lines_json,) in con.execute(
                """SELECT lines_json FROM pages WHERE run=? AND status='ok' AND (recipe_id IN (SELECT recipe_id FROM recipes)
                   OR recipe_id IN (SELECT recipe_id FROM hidden))""", (run,)):
            review.update(k for k in (mp.line_key(l["line"]) for l in json.loads(lines_json)) if k in rule_keys)
    agrees = {k: Counter() for k in review}
    if review:
        for rid, lines_json, db_json, db_only_json, is_hidden in con.execute(
                """SELECT p.recipe_id, p.lines_json, r.db_json, s.db_only_json, h.recipe_id IS NOT NULL
                   FROM pages p LEFT JOIN recipes r ON r.recipe_id=p.recipe_id AND r.url_key=p.url_key
                   LEFT JOIN results s ON s.recipe_id=p.recipe_id
                   LEFT JOIN hidden h ON h.recipe_id=p.recipe_id AND h.url_key=p.url_key
                   WHERE p.status='ok' AND (r.recipe_id IS NOT NULL OR h.recipe_id IS NOT NULL)"""):
            seen = set()
            for l in json.loads(lines_json):
                k = mp.line_key(l["line"])
                if k not in review or k in seen:
                    continue
                seen.add(k)
                support[k] += 1
                kind[k] = "review_rule"
                s = samples.setdefault(k, [])
                if len(s) < 3 and l["line"] not in s:
                    s.append(l["line"])
                if is_hidden:
                    hidden_support[k] += 1
                    instead.setdefault(k, Counter())
                else:
                    instead.setdefault(k, Counter()).update(json.loads(db_only_json or "[]"))
                    have = {n.lower() for n in json.loads(db_json or "[]")}
                    agrees[k]["visible"] += 1
                    agrees[k].update(n for n in matcher.saved[k].get("items", []) if n.lower() in have)
    candidates = []
    for n, (k, cnt) in enumerate(support.most_common(), 1):
        names, source = matcher.line(samples[k][0], []) or ([], "none")
        cand = {
            "n": n, "group": (n - 1) // RULE_GROUP_SIZE + 1, "key": k, "problem": kind[k], "recipes": cnt,
            "hidden_recipes": hidden_support[k],
            "sample_lines": samples[k], "now": {"ingredients": names, "source": source},
            "my_data_has_instead": [[name, c, round(c / cnt, 2)] for name, c in instead[k].most_common(5)],
        }
        if k in review:
            vis = agrees[k]["visible"]
            cand["my_data_has_rule_ingredients"] = [[nm, agrees[k][nm], round(agrees[k][nm] / vis, 2) if vis else None]
                                                 for nm in matcher.saved[k].get("items", [])]
        candidates.append(cand)
    for old in list(SNAP_DIR.glob("rules_input-*.json")) + list(SNAP_DIR.glob("rules_proposed-*.json")) + \
            [RULES_FINAL_FILE, SNAP_DIR / "rules_preview.json", SNAP_DIR / "rules_proposed.json"]:
        old.unlink(missing_ok=True)
    groups = candidates[-1]["group"] if candidates else 0
    for k in range(1, groups + 1):
        write_json(rules_input_file(k), {"group": k, "candidates": [c for c in candidates if c["group"] == k]})
    write_json(RULES_INPUT_FILE, {"groups": groups, "candidates": candidates})
    print(json.dumps({"candidates": len(candidates), "groups": groups, "per_group": RULE_GROUP_SIZE,
                      "in_one_recipe_only": sum(c["recipes"] == 1 for c in candidates),
                      "from_hidden_recipes": sum(1 for c in candidates if c["hidden_recipes"]),
                      "rules_to_review": len(review),
                      "top": [[c["key"], c["recipes"]] for c in candidates[:10]],
                      "files": f"{rel(SNAP_DIR)}/rules_input-1..{groups}.json" if groups else None},
                     ensure_ascii=False))


def clean_proposals(matcher, candidates, groups):
    """Validate the agents' files. Returns (rules, rejected, failed_groups). A missing or broken file only
    loses that group's rules; the others still go ahead."""
    data, failed = [], []
    for k in range(1, groups + 1):
        f = rules_proposed_file(k)
        try:
            part = json.loads(f.read_text())
        except FileNotFoundError:
            failed.append({"group": k, "why": "no file"})
            continue
        except ValueError as e:
            failed.append({"group": k, "why": f"not valid JSON: {e}"[:200]})
            continue
        if not isinstance(part, list) or len(part) > RULE_GROUP_SIZE:
            failed.append({"group": k, "why": f"must be a JSON list of at most {RULE_GROUP_SIZE} rules"})
            continue
        data += [(k, r) for r in part]
    rules, rejected, seen = [], [], set()
    for group, r in data:
        if not isinstance(r, dict) or set(r) - {"key", "ingredients", "confidence", "reason"}:
            rejected.append({"group": group, "rule": str(r)[:120], "why": "needs exactly key, ingredients, confidence, reason"})
            continue
        k, names, conf, reason = r.get("key"), r.get("ingredients"), r.get("confidence"), r.get("reason", "")
        cand = candidates.get(k) if isinstance(k, str) else None
        why = None
        if cand is None:
            why = "key isn't one of the candidates"
        elif cand["group"] != group:
            why = f"key belongs to group {cand['group']}, not {group}"
        elif k in seen:
            why = "duplicate key"
        elif conf not in ("high", "medium"):
            why = "confidence must be high or medium"
        elif not isinstance(names, list) or len(names) > 6 or not all(isinstance(x, str) and x.strip() for x in names):
            why = "ingredients must be a list of up to 6 names"
        elif not isinstance(reason, str) or len(reason) > 300:
            why = "reason must be text of at most 300 characters"
        elif (matcher.saved.get(k) or {}).get("source") in LOCKED_SOURCES:
            why = "that line is one of your own fixes (or a known name); rules never replace those"
        if why is None:
            found, unknown = mp.resolve_names(names, matcher.index)
            if unknown:
                why = f"not in my ingredient table: {', '.join(unknown)}"
        if why:
            rejected.append({"group": group, "key": k, "ingredients": names, "why": why})
            continue
        seen.add(k)
        rules.append({"key": k, "line": cand["sample_lines"][0], "ingredients": [e["name"] for e in found],
                      "ids": [e["id"] for e in found], "confidence": conf, "reason": reason.strip(),
                      "now": cand["now"], "recipes": cand["recipes"]})
    return rules, rejected, failed


def rule_entry(r, today):
    return {"key": r["key"], "line": r["line"], "items": r["ingredients"], "ids": r["ids"], "source": "rule",
            "updated": today}


def stale_rules(con, matcher, keep=()):
    """Saved rules (source "rule" only) that steps 1 and 2 no longer support: the page line isn't on any page
    of a recipe still in the snapshot (visible or hidden), or a mapped ingredient is no longer in my table.
    Lines of every page of a current recipe count, whatever its status, so an unread page never removes a rule."""
    rules = {k: e for k, e in matcher.saved.items() if e.get("source") == "rule" and k not in keep}
    if not rules:
        return []
    pages = con.execute(
        """SELECT COUNT(*) FROM pages p WHERE p.status='ok' AND (
             p.recipe_id IN (SELECT recipe_id FROM recipes) OR p.recipe_id IN (SELECT recipe_id FROM hidden))""").fetchone()[0]
    live, key_of = set(), {}
    if pages:   # an empty snapshot says nothing about which lines exist
        for (lines_json,) in con.execute(
                """SELECT p.lines_json FROM pages p WHERE p.recipe_id IN (SELECT recipe_id FROM recipes)
                   OR p.recipe_id IN (SELECT recipe_id FROM hidden)"""):
            for l in json.loads(lines_json or "[]"):
                k = key_of.get(l["line"])
                if k is None:
                    k = key_of[l["line"]] = mp.line_key(l["line"])
                if k in rules:
                    live.add(k)
    out = []
    for k, e in sorted(rules.items()):
        gone_ids = [i for i in e.get("ids", []) if i not in matcher.ids_to_name]
        why = []
        if pages and k not in live:
            why.append("the line is no longer on any recipe page in the snapshot")
        if gone_ids:
            why.append(f"{len(gone_ids)} of its ingredient(s) no longer in my table")
        if why:
            out.append({"key": k, "line": e["line"], "ingredients": e.get("items", []), "ids": e.get("ids", []),
                        "updated": e.get("updated"), "why": "; ".join(why)})
    return out


def cmd_rules_check(a, explicit, loaded):
    """Merge every rule maker's proposals into the final rules: validated, one per key, numbered, with each
    rule's effect on the snapshot, plus the saved rules to remove (see stale_rules), numbered after them.
    Writes only rules_final.json; nothing is saved to the mapper."""
    con = open_db()
    matcher = base_matcher(con)
    try:
        inp = json.loads(RULES_INPUT_FILE.read_text())
        candidates = {c["key"]: c for c in inp["candidates"]}
    except (OSError, ValueError, KeyError, TypeError):
        mp.fail(1, f"run `snapshot.py rules-input` first ({rel(RULES_INPUT_FILE)} missing or unreadable)")
    if a.groups != inp.get("groups"):
        mp.fail(1, f"--groups must be {inp.get('groups')}, the number of groups rules-input made")
    phash = proposals_hash(a.groups)
    rules, rejected, failed = clean_proposals(matcher, candidates, a.groups)
    today = now().date().isoformat()
    by_key = {r["key"]: r for r in rules}

    # recipes whose page has a line with one of the rules' keys
    affected, key_of = [], {}
    for rid, db_json, lines_json in con.execute(
            """SELECT r.recipe_id, r.db_json, p.lines_json FROM pages p JOIN recipes r ON r.recipe_id=p.recipe_id
               WHERE p.status='ok' AND p.url_key=r.url_key"""):
        lines = json.loads(lines_json)
        keys = set()
        for l in lines:
            k = key_of.get(l["line"])
            if k is None:
                k = key_of[l["line"]] = mp.line_key(l["line"])
            if k in by_key:
                keys.add(k)
        if keys:
            affected.append((json.loads(db_json), lines, keys))

    def diffs(db_names, lines, m):
        status, _, on_site, db_only, unmapped, _ = compare(db_names, lines, m)
        return status, len(on_site) + len(db_only), len(unmapped)

    per_rule = {k: Counter() for k in by_key}
    together = Counter()
    transitions = Counter()
    all_rules = matcher.with_rules({k: rule_entry(r, today) for k, r in by_key.items()})
    for db_names, lines, keys in affected:
        s0, d0, u0 = diffs(db_names, lines, matcher)
        s1, d1, u1 = diffs(db_names, lines, all_rules)
        together.update(recipes=1, diff_before=d0, diff_after=d1, unmapped_before=u0, unmapped_after=u1)
        if s0 != s1:
            transitions[f"{s0} -> {s1}"] += 1
        for k in keys:
            s2, d2, u2 = diffs(db_names, lines, matcher.with_rules({k: rule_entry(by_key[k], today)}))
            per_rule[k].update(recipes=1, fixed=max(d0 - d2, 0), added=max(d2 - d0, 0), lines_mapped=max(u0 - u2, 0))
            if s0 != "match" and s2 == "match":
                per_rule[k]["now_match"] += 1
            if s0 == "match" and s2 != "match":
                per_rule[k]["no_longer_match"] += 1

    def warning(eff):
        w = []
        if eff["added"] > eff["fixed"]:
            w.append("adds more differences than it fixes")
        if eff["no_longer_match"]:
            w.append(f"{eff['no_longer_match']} recipe(s) that match today would stop matching")
        return "; ".join(w) or None

    numbered = []
    for n, r in enumerate(sorted(rules, key=lambda r: (bool(warning(per_rule[r["key"]])),
                                                       -(per_rule[r["key"]]["fixed"] - per_rule[r["key"]]["added"]),
                                                       -r["recipes"])), 1):
        eff = per_rule[r["key"]]
        saved = matcher.saved.get(r["key"])
        same = bool(saved) and saved.get("source") == "rule" and sorted(saved.get("ids", [])) == sorted(r["ids"])
        numbered.append({"n": n, **r, "action": "already saved" if same else ("change" if saved else "add"),
                         "effect": {"recipes": eff["recipes"], "differences_fixed": eff["fixed"],
                                    "differences_added": eff["added"], "lines_now_mapped": eff["lines_mapped"],
                                    "recipes_now_match": eff["now_match"], "recipes_no_longer_match": eff["no_longer_match"]},
                         "warning": warning(eff), "status": "already applied" if same else "proposed"})
    removals = [{"n": len(numbered) + i, "action": "remove", **s, "status": "proposed"}
                for i, s in enumerate(stale_rules(con, matcher, keep=by_key), 1)]
    preview = {
        "created_at": now().isoformat(timespec="seconds"),
        "applied_at": None,
        "groups": a.groups,
        "proposed_hash": phash,
        "failed_groups": failed,
        "rules": numbered,
        "remove": removals,
        "rejected": rejected,
        "totals": {"candidates": len(candidates), "rules": len(numbered), "to_remove": len(removals),
                   "high": sum(r["confidence"] == "high" for r in numbered),
                   "medium": sum(r["confidence"] == "medium" for r in numbered),
                   "no_ingredient": sum(not r["ingredients"] for r in numbered),
                   "already_applied": sum(r["status"] == "already applied" for r in numbered),
                   "rejected": len(rejected), "failed_groups": len(failed), "recipes_affected": together["recipes"],
                   "differences_before": together["diff_before"], "differences_after": together["diff_after"],
                   "unmapped_lines_before": together["unmapped_before"], "unmapped_lines_after": together["unmapped_after"],
                   "status_changes": dict(transitions)},
    }
    write_json(RULES_FINAL_FILE, preview)
    print(json.dumps({**preview["totals"], "with_warning": sum(bool(r["warning"]) for r in numbered),
                      "remove_first_20": [[r["n"], r["key"], r["why"]] for r in removals[:20]],
                      "rejected_first_20": rejected[:20], "failed_groups_list": failed,
                      "final_file": rel(RULES_FINAL_FILE)}, ensure_ascii=False))


def cmd_rules_apply(a, explicit, loaded):
    """Save the final rules and remove the listed stale rules (minus --skip N …) in ingredient_mapper.json,
    after a backup, and record in
    rules_final.json what happened to each rule."""
    try:
        preview = json.loads(RULES_FINAL_FILE.read_text())
    except (OSError, ValueError):
        mp.fail(1, "run `snapshot.py rules-check` first")
    if preview.get("applied_at"):
        mp.fail(1, f"these final rules were already applied at {preview['applied_at']}; "
                   "run `snapshot.py rules-input` to start a new set")
    if proposals_hash(preview.get("groups", 0)) != preview.get("proposed_hash"):
        mp.fail(1, "the proposals changed since the final rules were made: run `snapshot.py rules-check` again")
    removals = preview.get("remove", [])
    numbers = {r["n"] for r in preview["rules"] + removals}
    bad = [n for n in a.skip if n not in numbers]
    if bad:
        mp.fail(1, f"no rule numbered {', '.join(map(str, bad))} in the final rules")
    con = open_db()
    valid_ids = {i for (i,) in con.execute("SELECT ingredient_id FROM ingredients")}
    entries = mp.load_mapper()
    mapper_file = Path(mp.MAPPER_FILE)
    backup = None
    if mapper_file.is_file():
        backup = mapper_file.with_name(f"{mapper_file.stem}.backup-{now().strftime('%Y%m%d-%H%M%S')}.json")
        backup.write_bytes(mapper_file.read_bytes())
    today, applied, skipped, refused = now().date().isoformat(), [], [], []
    for r in preview["rules"]:
        if r["status"] == "already applied":
            continue
        if r["n"] in a.skip:
            skipped.append(r["n"])
            r["status"] = "skipped"
            continue
        if (entries.get(r["key"]) or {}).get("source") in LOCKED_SOURCES:
            refused.append({"n": r["n"], "why": "now one of your own fixes"})
            r["status"] = "refused: now one of your own fixes"
            continue
        if not set(r["ids"]) <= valid_ids:
            refused.append({"n": r["n"], "why": "an ingredient is no longer in my table"})
            r["status"] = "refused: an ingredient is no longer in my table"
            continue
        entries[r["key"]] = rule_entry(r, today)
        applied.append(r["n"])
        r["status"] = "applied"
    removed = []
    for r in removals:
        if r["n"] in a.skip:
            skipped.append(r["n"])
            r["status"] = "skipped"
            continue
        e = entries.get(r["key"])
        if not e or e.get("source") != "rule" or sorted(e.get("ids", [])) != sorted(r["ids"]):
            refused.append({"n": r["n"], "why": "that mapper entry changed since the final rules were made"})
            r["status"] = "refused: changed since the final rules were made"
            continue
        del entries[r["key"]]
        removed.append(r["n"])
        r["status"] = "removed"
    if applied or removed:
        mp.save_mapper(entries)
    elif backup:
        backup.unlink()   # nothing changed, so no backup needed
        backup = None
    preview["applied_at"] = now().isoformat(timespec="seconds")
    preview["mapper_backup"] = rel(backup) if backup else None
    write_json(RULES_FINAL_FILE, preview)
    save_history("rules-apply", [RULES_FINAL_FILE, RULES_INPUT_FILE])
    print(json.dumps({"applied": len(applied), "removed": len(removed), "skipped": skipped, "refused": refused,
                      "mapper_file": rel(mp.MAPPER_FILE), "backup": rel(backup) if backup else None,
                      "next": "run `snapshot.py build --groups 0` to compare again with the new rules"}))


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file")
    explicit = pre.parse_known_args(argv)[0].env_file
    loaded = mp.load_env(explicit)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file")
    common.add_argument("--region", default=mp.env_region())
    common.add_argument("--recipe-table", default=mp.os.getenv("RECIPE_TABLE"))
    common.add_argument("--ingredient-table", default=mp.os.getenv("INGREDIENT_TABLE"))
    ap = argparse.ArgumentParser(description="Compare visible recipes' web pages with their ingredients in my database.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sync", parents=[common], help="database side: new, changed and gone recipes (reads tables)")
    p.add_argument("--full", action="store_true", help="scan the whole table even if an incremental scan would do")
    p.add_argument("--fresh", action="store_true", help="start the snapshot over")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("fetch", parents=[common], help="read pages by script (no database)")
    p.add_argument("--limit", type=int, default=1000, help="visible recipes' pages")
    p.add_argument("--hidden-limit", type=int, default=MAX_HIDDEN, help="hidden recipes' pages (max 100)")
    p.add_argument("--max-seconds", type=int, default=480, help="stop starting new pages after this long")
    p.set_defaults(fn=cmd_fetch)
    p = sub.add_parser("todo", parents=[common], help="pages the script couldn't read, for the agents")
    p.add_argument("--limit", type=int, default=50, help="visible recipes' pages")
    p.add_argument("--hidden-limit", type=int, default=MAX_HIDDEN, help="hidden recipes' pages (max 100)")
    p.set_defaults(fn=cmd_todo)
    p = sub.add_parser("build", parents=[common], help="take in agent results and compare (no database)")
    p.add_argument("--groups", type=int, required=True)
    p.set_defaults(fn=cmd_build)
    p = sub.add_parser("export", parents=[common], help="every compared recipe as JSON lines (no database)")
    p.add_argument("--status", choices=["match", "differs", "db_empty"])
    p.set_defaults(fn=cmd_export)
    p = sub.add_parser("fill-sync", parents=[common], help="hidden recipes with no ingredients (reads the recipe table)")
    p.set_defaults(fn=cmd_fill_sync)
    p = sub.add_parser("fill-plan", parents=[common], help="map hidden recipes' author ingredients (no database)")
    p.add_argument("--limit", type=int, default=MAX_HIDDEN, help="at most this many ready recipes (max 100)")
    p.set_defaults(fn=cmd_fill_plan)
    p = sub.add_parser("fill-apply", parents=[common], help="save fill_plan.json's ingredients (WRITES, needs --yes)")
    p.add_argument("--yes", action="store_true", help="really write (only after I approved)")
    p.add_argument("--skip", type=int, action="append", default=[], metavar="N", help="leave out recipe N (repeatable)")
    p.add_argument("--max-seconds", type=int, default=480, help="stop starting new writes after this long")
    p.set_defaults(fn=cmd_fill_apply)
    p = sub.add_parser("fill-undo", parents=[common], help="take back what fill-apply saved (WRITES with --yes)")
    p.add_argument("--plan", help="a fill_plan.json from data/history/ (default: the current one)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true", help="really write (only after I approved)")
    p.add_argument("--skip", type=int, action="append", default=[], metavar="N", help="leave out recipe N (repeatable)")
    p.set_defaults(fn=cmd_fill_undo)
    p = sub.add_parser("stamp", parents=[common], help="set updated_at on visible recipes that have none (WRITES with --yes)")
    p.add_argument("--dry-run", action="store_true", help="only count them; no database access")
    p.add_argument("--yes", action="store_true", help="really write (only after I approved)")
    p.add_argument("--max-seconds", type=int, default=480, help="stop starting new writes after this long")
    p.set_defaults(fn=cmd_stamp)
    p = sub.add_parser("rules-input", parents=[common], help="every line that needs a mapping rule, in groups")
    p.set_defaults(fn=cmd_rules_input)
    p = sub.add_parser("rules-check", parents=[common], help="merge the rule makers' proposals into the final rules, with their effect")
    p.add_argument("--groups", type=int, required=True)
    p.set_defaults(fn=cmd_rules_check)
    p = sub.add_parser("rules-apply", parents=[common], help="save the final rules into ingredient_mapper.json")
    p.add_argument("--skip", type=int, action="append", default=[], metavar="N", help="leave out rule N (repeatable)")
    p.set_defaults(fn=cmd_rules_apply)
    a = ap.parse_args(argv)
    try:
        a.fn(a, explicit, loaded)
    except SystemExit:
        raise
    except Exception as e:  # short AWS messages instead of tracebacks
        from botocore.exceptions import BotoCoreError, ClientError
        if isinstance(e, ClientError):
            code = e.response["Error"]["Code"]
            mp.fail(2 if code == "ResourceNotFoundException" else 3,
                    "a table was not found in this region" if code == "ResourceNotFoundException"
                    else f"AWS error ({code}); re-running is safe")
        if isinstance(e, BotoCoreError):
            mp.fail(3, f"{type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
