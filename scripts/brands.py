#!/usr/bin/env python3
"""
Independent ingredient brands for /brand-workflow. `sync` only scans my brands table (BRAND_TABLE in .env),
`plan` only scans my ingredient table (INGREDIENT_TABLE), and `check` writes files under data/brands/.
The one database write is `insert --yes`, which saves new_brands.json into my brands table, only after I
approve the `insert --dry-run` preview.

    python3 scripts/brands.py sync                   # brands already saved in my brands table -> existing_brands.json/.txt
    python3 scripts/brands.py plan                   # my ingredients (names + ids); groups of the ones with no brands yet
    python3 scripts/brands.py plan --count 100       # find 100 new brands (matched to my ingredients)
    python3 scripts/brands.py check --groups 40      # validate + URL-check the scouts' files -> brands.json, report.md
    python3 scripts/brands.py check --groups 40 --no-url-check   # skip opening the websites (testing only)
    python3 scripts/brands.py insert --dry-run       # preview what would be saved -> insert_plan.json (no writes)
    python3 scripts/brands.py insert --yes --skip 3  # WRITES: saves the previewed brands (minus 3) to my brands table

insert
  - Also updates saved brands' selling_ingredients: ingredient_ids no longer in my ingredient table are
    removed (unless ingredient_ids.json is over a day old or over half the ids look gone), and ingredients
    the scouts found a saved brand selling (saved_brand_matches.json, written by check) are added.
    Conditional update: only if selling_ingredients is still what the preview saw.
  - --dry-run: re-reads my brands table, checks every brand in new_brands.json ({name, url,
    selling_ingredients}: ids must be in my ingredient table, not already saved by name or website),
    numbers them, and writes insert_plan.json. Writes nothing to the database.
  - --yes: refuses unless the preview exists, isn't saved yet, and neither it nor new_brands.json changed.
    Checks the table again, then puts each brand exactly as {"brand_id": a new uuid4, "name",
    "selling_ingredients": [ingredient_id, ...], "url"}, never overwriting an item (conditional put). The
    table must be keyed on brand_id (string), with no sort key. Refreshes existing_brands.json/.txt afterwards.

sync
  - Scans BRAND_TABLE (read-only). For each item it takes the brand name (attribute name, brand, brand_name,
    or title) and every URL in it, saved as main URLs (home pages). Writes data/brands/existing_brands.json
    and existing_brands.txt (one "name | main URL" line per brand, for the scouts to search).

plan
  - Scans my ingredient table (read-only: ingredient_id, name) into data/brands/ingredient_ids.json.
  - Without --count: picks every ingredient with no brands yet: never searched (new in my table, or the
    scout failed) or none found NONE_DAYS+ days ago. Commodity basics are never searched again.
  - With --count N: finds N new brands. It searches about N / BRANDS_PER_INGREDIENT ingredients (no brands yet
    first, then ones that have some, oldest search first), gives each group its share as brand_quota, and
    check keeps at most N new brands this run (a brand found for several ingredients counts once).
  - Groups similar ones together, GROUP_SIZE per brand-scout agent.
  - Clears the last run's groups and scout files (brands.json is kept until check replaces it).

check
  - Reads data/brands/research/scout-K.json for K = 1..groups. A missing or broken file only loses that group.
  - Validates every brand: fields, sizes, exact ingredient of that group, the brand's own website (not a
    marketplace), no parent company, not already in my brands table (same name or same website; run `sync` first), not a blocked parent company or store brand (criteria.md, "## Brands").
  - Opens each brand's website, About page and product page (in parallel, public addresses only): a page
    that doesn't exist rejects the brand; a site that blocks scripts is kept but marked unverified.
  - Finds each brand's logo on its home page (schema.org logo, og:logo, an <img> named logo, apple-touch-icon,
    site icon; only URLs on the brand's own website, checked to be an image): for brands waiting to be saved,
    and for up to SAVED_LOGOS_PER_RUN saved brands with no image or one from another host (saved_brand_images.json, added by insert). No logo: retried after LOGO_RETRY_DAYS.
  - Saves the main URL (home page) of every URL found: each brand's `main_url` (its website) and
    `product_main_url` (where the product is sold), all of them in brands.json's `main_urls`, and the
    brands' own home pages, one per line, in data/brands/brand_sites.txt.
  - Writes data/brands/new_brands.json: one entry per brand not in my brands table, matched to my ingredients,
    as {"name": brand name, "url": its main URL, "selling_ingredients": [ingredient_id, ...]}.
  - Writes data/brands/brands.json (by ingredient, with what's new since the last run; the last run is kept
    as brands.previous.json) and data/brands/report.md.
"""
import argparse
import hashlib
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import quote, urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CRITERIA_FILE = ROOT / "criteria.md"
BRANDS_DIR = DATA_DIR / "brands"
GROUPS_DIR = BRANDS_DIR / "groups"
RESEARCH_DIR = BRANDS_DIR / "research"
PLAN_FILE = BRANDS_DIR / "plan.json"
IDS_FILE = BRANDS_DIR / "ingredient_ids.json"      # my ingredient names -> ingredient_ids (written by plan)
NEW_FILE = BRANDS_DIR / "new_brands.json"          # [{name, url, selling_ingredients: [ingredient_id]}]
IMAGES_FILE = BRANDS_DIR / "saved_brand_images.json"    # logos found for saved brands that have no image yet
MATCHES_FILE = BRANDS_DIR / "saved_brand_matches.json"  # saved brands found selling more of my ingredients
INSERT_PLAN_FILE = BRANDS_DIR / "insert_plan.json"  # the preview I approve, then the record of what was saved
BRANDS_FILE = BRANDS_DIR / "brands.json"
SITES_FILE = BRANDS_DIR / "brand_sites.txt"
PREVIOUS_FILE = BRANDS_DIR / "brands.previous.json"
REPORT_FILE = BRANDS_DIR / "report.md"
EXISTING_FILE = BRANDS_DIR / "existing_brands.json"
EXISTING_TXT = BRANDS_DIR / "existing_brands.txt"
NAME_ATTRS = ("name", "brand", "brand_name", "title")
URL_ATTRS = ("main_url", "website", "url", "site", "link", "homepage")

GROUP_SIZE = 20          # ingredients per brand-scout agent (similar ingredients grouped together)
MAX_BRANDS = 5           # new brands per ingredient per run
MAX_COUNT = 1000         # --count: new brands to find in one run
BRANDS_PER_INGREDIENT = 2   # with --count, about this many new brands are expected per ingredient searched
NONE_DAYS = 60           # an ingredient with none found is tried again after this many days
URL_WORKERS = 16
PER_HOST = 2
URL_TIMEOUT = 15
READ_BYTES = 65536
LOGO_PAGE_BYTES = 600_000   # how much of a home page is read to find its logo
LOGO_RETRY_DAYS = 30        # a site where no logo was found is tried again after this many days
SAVED_LOGOS_PER_RUN = 300   # saved brands without an image checked per run
SIZES = ("craft", "small", "mid-size")
STATUSES = ("found", "commodity", "none_found")
FIELDS = {"brand", "website", "about_url", "product_url", "product_name", "size", "owner", "parent_company",
          "us_online", "where_to_buy", "evidence"}
MARKETPLACES = ("amazon.", "walmart.", "target.com", "kroger.", "instacart.", "ebay.", "costco.", "samsclub.",
                "wholefoodsmarket.", "thrivemarket.", "heb.com", "safeway.", "albertsons.", "publix.", "aldi.",
                "traderjoes.", "iherb.", "vitacost.", "worldmarket.", "walgreens.", "cvs.")
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15"


def fail(code, message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def now():
    return datetime.now(timezone.utc)


def rel(p):
    try:
        return str(Path(p).resolve().relative_to(ROOT))
    except ValueError:
        return str(p)


def write_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")


def group_file(k):
    return GROUPS_DIR / f"group-{k}.json"


def scout_file(k):
    return RESEARCH_DIR / f"scout-{k}.json"


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()


# ---------- sync: brands already saved (read-only) ----------
def strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, (list, set, tuple)):
        for x in v:
            yield from strings(x)
    elif isinstance(v, dict):
        for x in v.values():
            yield from strings(x)


def env(a):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import mapper as mp
    return mp, mp.load_env(a.env_file)


def brand_table(a):
    mp, loaded = env(a)
    region = a.region or mp.env_region()
    table_name = a.brand_table or os.getenv("BRAND_TABLE")
    mp.need(region, "region", "DB_REGION_NAME", a.env_file, loaded)
    mp.need(table_name, "brand table", "BRAND_TABLE", a.env_file, loaded)
    if not mp.TABLE_RE.match(table_name):
        fail(1, f"invalid table name: {table_name}")
    import boto3
    return boto3.resource("dynamodb", region_name=region).Table(table_name), table_name


def read_saved(table):
    """Every brand in my brands table: (items, brands [{name, main_urls}], stats)."""
    items, kwargs = [], {}
    while True:
        resp = table.scan(**kwargs)
        items += resp.get("Items", [])
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    brands, name_attrs, url_attrs, no_name = [], Counter(), Counter(), 0
    for it in items:
        attr = next((k for k in NAME_ATTRS if isinstance(it.get(k), str) and it[k].strip()), None)
        if attr is None:
            attr = next((k for k in it if k.lower() in NAME_ATTRS and isinstance(it[k], str) and it[k].strip()), None)
        urls = set()
        for k, v in it.items():
            if k.lower() in ("image", "logo", "selling_ingredients"):
                continue                                  # a logo URL isn't the brand's website
            for t in strings(v):
                if url_ok(t):
                    urls.add(main_url(t))
                    url_attrs[k] += 1
                elif k.lower() in URL_ATTRS and "." in t and " " not in t.strip() and url_ok("https://" + t.strip()):
                    urls.add(main_url("https://" + t.strip()))   # a bare domain like redboat.com
                    url_attrs[k] += 1
        if attr is None and not urls:
            no_name += 1
            continue
        if attr:
            name_attrs[attr] += 1
        else:
            no_name += 1
        sells = it.get("selling_ingredients")
        brands.append({"name": it[attr].strip() if attr else None, "main_urls": sorted(urls),
                       "brand_id": it.get("brand_id") if isinstance(it.get("brand_id"), str) else None,
                       "image": it.get("image") if isinstance(it.get("image"), str) and it["image"].strip() else None,
                       "selling_ingredients": [x for x in sells if isinstance(x, str)] if isinstance(sells, list) else None})
    brands.sort(key=lambda b: (b["name"] or "").lower())
    return items, brands, {"name_attribute": dict(name_attrs), "url_attributes": dict(url_attrs),
                           "items_without_a_name": no_name}


def id_names():
    try:
        return {i: n for n, v in json.loads(IDS_FILE.read_text()).items() for i in v}
    except (OSError, ValueError, AttributeError):
        return {}


def save_existing(table_name, items, brands):
    write_json(EXISTING_FILE, {"synced_at": now().isoformat(timespec="seconds"), "table": table_name,
                               "items": len(items), "brands": brands})
    names = id_names()      # written by plan, which runs first

    def sells(b):
        got = sorted({names[i] for i in b.get("selling_ingredients") or [] if i in names}, key=str.lower)
        return f" | sells: {', '.join(got)}" if got else ""
    EXISTING_TXT.write_text("".join(f"{b['name'] or '(no name)'} | {' '.join(b['main_urls']) or '(no website)'}{sells(b)}\n"
                                    for b in brands))


def cmd_sync(a):
    table, table_name = brand_table(a)
    items, brands, stats = read_saved(table)
    save_existing(table_name, items, brands)
    print(json.dumps({"table": table_name, "items": len(items), "brands": len(brands),
                      "with_website": sum(bool(b["main_urls"]) for b in brands), **stats,
                      "file": rel(EXISTING_FILE), "list": rel(EXISTING_TXT)}))


def load_existing():
    try:
        data = json.loads(EXISTING_FILE.read_text())
        brands = data["brands"]
    except (OSError, ValueError, KeyError, TypeError):
        fail(1, f"{rel(EXISTING_FILE)} is missing: run `python3 scripts/brands.py sync` first, so saved brands aren't found again")
    names = {norm(b["name"]): b for b in brands if b.get("name") and norm(b["name"])}
    sites = {host_of(u): b for b in brands for u in b.get("main_urls", [])}
    return names, sites, data.get("synced_at")


# ---------- insert: new_brands.json -> my brands table (only after I approve) ----------
def utc_now_iso():
    return now().strftime("%Y-%m-%dT%H:%M:%SZ")


def plan_hash(rows):
    return hashlib.sha1(json.dumps([[r["n"], r["item"]] for r in rows], sort_keys=True).encode()).hexdigest()


def key_schema(table, table_name):
    """The brands table must be keyed on brand_id (a string) with no sort key: every brand gets a new uuid4."""
    desc = table.meta.client.describe_table(TableName=table_name)["Table"]
    keys = {k["KeyType"]: k["AttributeName"] for k in desc["KeySchema"]}
    types = {d["AttributeName"]: d["AttributeType"] for d in desc.get("AttributeDefinitions", [])}
    if keys.get("HASH") != "brand_id" or keys.get("RANGE") or types.get("brand_id") != "S":
        fail(2, f"'{table_name}' must be keyed on brand_id (string) with no sort key; it has "
                f"{keys.get('HASH')} ({types.get(keys.get('HASH'))})" + (f" and sort key {keys['RANGE']}" if keys.get("RANGE") else ""))
    return "brand_id", None, "new uuid4"


REMOVE_MAX_SHARE = 0.5   # never drop more than this share of the ingredient_ids my brands use in one run
PLAN_MAX_AGE_HOURS = 24  # ingredient ids older than this aren't trusted for removing ingredients from brands


def insert_rows(table):
    """Number every change: new brands from new_brands.json (kind "new"), then saved brands whose
    selling_ingredients change (kind "update": ids no longer in my ingredient table removed, ids from
    saved_brand_matches.json added). Each is ready, or not saved with the reason."""
    try:
        new = json.loads(NEW_FILE.read_text())
        assert isinstance(new, list)
    except (OSError, ValueError, AssertionError):
        fail(1, f"{rel(NEW_FILE)} is missing or unreadable: run `python3 scripts/brands.py check` first")
    valid_ids = {i for v in load_ids().values() for i in v}
    items, saved, _ = read_saved(table)           # fresh: the table may have changed since sync
    saved_names = {norm(b["name"]) for b in saved if b.get("name")}
    saved_sites = {host_of(u) for b in saved for u in b["main_urls"]}
    rows, names, sites = [], set(), set()
    for b in new:
        why = None
        if not (isinstance(b, dict) and {"name", "url", "selling_ingredients"} <= set(b) <= {"name", "url", "selling_ingredients", "image"}):
            why, item = "needs exactly name, url, selling_ingredients (and image)", None
        else:
            item = {"name": b["name"], "url": b["url"], "selling_ingredients": b["selling_ingredients"],
                    "image": b.get("image") if url_ok(b.get("image")) else None}
            ids = b["selling_ingredients"]
            if not isinstance(b["name"], str) or not 0 < len(b["name"].strip()) <= 80:
                why = "name must be text of 1-80 characters"
            elif not url_ok(b["url"]):
                why = "url must be an http(s) URL"
            elif not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                why = "selling_ingredients must list ingredient_ids"
            elif set(ids) - valid_ids:
                why = "an ingredient_id isn't in my ingredient table"
            elif norm(b["name"]) in saved_names or host_of(b["url"]) in saved_sites:
                why = "already saved in my brands table"
            elif norm(b["name"]) in names or host_of(b["url"]) in sites:
                why = "listed twice in new_brands.json"
        if item and not why:
            names.add(norm(item["name"]))
            sites.add(host_of(item["url"]))
        rows.append({"n": len(rows) + 1, "kind": "new", "item": item or str(b)[:120],
                     "status": "ready" if not why else f"not saved: {why}"})

    # saved brands: drop ingredients that left my table, add ingredients the scouts found them selling,
    # and add a logo (image) to those that have none
    matches, images = load_matches(), load_images()
    try:
        plan_age = (now() - datetime.fromisoformat(json.loads(PLAN_FILE.read_text())["created_at"])).total_seconds() / 3600
    except (OSError, ValueError, KeyError, TypeError):
        plan_age = None
    used = {i for b in saved for i in b.get("selling_ingredients") or []}
    gone = used - valid_ids
    removal_ok, removal_note = True, None
    if gone and (plan_age is None or plan_age > PLAN_MAX_AGE_HOURS):
        removal_ok, removal_note = False, f"my ingredient ids are older than {PLAN_MAX_AGE_HOURS} hours: run plan again"
    elif gone and len(gone) > max(5, REMOVE_MAX_SHARE * len(used)):
        removal_ok, removal_note = False, (f"{len(gone)} of the {len(used)} ingredient_ids my brands use are gone "
                                           "from my ingredient table; that looks like a bad read, so nothing is removed")
    for b in sorted(saved, key=lambda b: (b["name"] or "").lower()):
        if not b.get("brand_id"):
            continue
        before = b.get("selling_ingredients")
        cur = list(before or [])
        remove = [i for i in cur if i not in valid_ids] if removal_ok else []
        add = [i for i in (matches.get(b["brand_id"]) or {}).get("add", {}) if i in valid_ids and i not in cur]
        found = (images.get(b["brand_id"]) or {}).get("image")
        own = b.get("image") and any(own_site(b["image"], u) for u in b["main_urls"])
        image = found if found and not own and found != b.get("image") else None
        image_before = b.get("image") if image else None
        if not remove and not add and not image:
            continue
        after = [i for i in cur if i not in remove] + add
        rows.append({"n": len(rows) + 1, "kind": "update",
                     "item": {"brand_id": b["brand_id"], "name": b["name"], "before": before, "after": after,
                              "remove": remove, "add": add, "image": image, "image_before": image_before},
                     "status": "ready"})
    return rows, len(items), {"ids_gone_from_my_table": len(gone), "removal_blocked": removal_note}


def cmd_insert(a):
    if a.dry_run == a.yes:
        fail(1, "pass exactly one of --dry-run (preview, writes nothing) or --yes (saves, only after I approve)")
    table, table_name = brand_table(a)
    hk, rk, fill = key_schema(table, table_name)
    source = hashlib.sha1(NEW_FILE.read_bytes() + b"".join(f.read_bytes() for f in (MATCHES_FILE, IMAGES_FILE) if f.is_file())).hexdigest() \
        if NEW_FILE.is_file() else None
    if a.dry_run:
        rows, saved, removal = insert_rows(table)
        names = id_names()
        ready = [r for r in rows if r["status"] == "ready"]
        write_json(INSERT_PLAN_FILE, {"created_at": now().isoformat(timespec="seconds"), "applied_at": None,
                                      "table": table_name, "key": hk, "source_hash": source,
                                      "plan_hash": plan_hash(ready), "rows": rows})
        new_ready = [r for r in ready if r["kind"] == "new"]
        upd = [r for r in ready if r["kind"] == "update"]
        print(json.dumps({"table": table_name, "dry_run": True, "saved_now": saved,
                          "new_ready": len(new_ready), "updates_ready": len(upd),
                          "ingredients_removed": sum(len(r["item"]["remove"]) for r in upd),
                          "ingredients_added": sum(len(r["item"]["add"]) for r in upd),
                          "brands_left_with_no_ingredients": sum(not r["item"]["after"] for r in upd),
                          "new_with_image": sum(bool(r["item"]["image"]) for r in new_ready),
                          "logos_added_to_saved_brands": sum(bool(r["item"]["image"]) and not r["item"].get("image_before") for r in upd),
                          "logos_replaced_on_saved_brands": sum(bool(r["item"].get("image_before")) for r in upd),
                          **removal,
                          "not_saved": len(rows) - len(ready),
                          "not_saved_reasons": Counter(r["status"] for r in rows if r["status"] != "ready").most_common(),
                          "preview_new": [{"n": r["n"], "name": r["item"]["name"], "url": r["item"]["url"],
                                           "image": r["item"]["image"],
                                           "ingredients": sorted({names.get(i, i) for i in r["item"]["selling_ingredients"]})}
                                          for r in new_ready[:20]],
                          "preview_updates": [{"n": r["n"], "name": r["item"]["name"], "brand_id": r["item"]["brand_id"],
                                               "remove": r["item"]["remove"],
                                               "add": sorted({names.get(i, i) for i in r["item"]["add"]}),
                                               "image": r["item"]["image"],
                                               "replaces_image": r["item"].get("image_before")}
                                              for r in upd[:20]],
                          "plan_file": rel(INSERT_PLAN_FILE)}, ensure_ascii=False))
        return
    try:
        plan = json.loads(INSERT_PLAN_FILE.read_text())
    except (OSError, ValueError):
        fail(1, "run `python3 scripts/brands.py insert --dry-run` first, and approve its preview")
    if plan.get("applied_at"):
        fail(1, f"this preview was already saved at {plan['applied_at']}; run --dry-run again for a new one")
    if plan.get("table") != table_name or plan.get("key") != hk:
        fail(1, "the table changed since the preview: run --dry-run again and approve the new preview")
    if source != plan.get("source_hash"):
        fail(1, f"{rel(NEW_FILE)} or {rel(MATCHES_FILE)} changed since the preview: run --dry-run again and approve the new preview")
    ready = [r for r in plan["rows"] if r["status"] == "ready"]
    if plan_hash(ready) != plan.get("plan_hash"):
        fail(1, "the preview file was changed: run --dry-run again and approve the new preview")
    bad = [n for n in a.skip if n not in {r["n"] for r in ready}]
    if bad:
        fail(1, f"nothing ready to save is numbered {', '.join(map(str, bad))}")
    fresh_rows = insert_rows(table)[0]             # still the same in the table right now?
    fresh_new = {r["item"]["name"]: r["status"] for r in fresh_rows if r["kind"] == "new" and isinstance(r["item"], dict)}
    fresh_upd = {r["item"]["brand_id"]: r["item"] for r in fresh_rows if r["kind"] == "update"}
    from botocore.exceptions import ClientError
    counts, saved_names, updated_names, applied_adds = Counter(), [], [], {}
    for r in ready:
        it = r["item"]
        if r["n"] in a.skip:
            r["status"] = "skipped"
        elif r["kind"] == "new":
            if fresh_new.get(it["name"]) != "ready":
                r["status"] = fresh_new.get(it["name"], "not saved: changed")
            else:
                # exactly the shape I asked for: brand_id, name, selling_ingredients, url, image (the logo, when found)
                item = {"brand_id": str(uuid.uuid4()), "name": it["name"].strip(),
                        "selling_ingredients": list(it["selling_ingredients"]), "url": it["url"]}
                if it.get("image"):
                    item["image"] = it["image"]
                try:
                    table.put_item(Item=item, ConditionExpression="attribute_not_exists(#k)",
                                   ExpressionAttributeNames={"#k": hk})   # never overwrite
                    r["status"], r["key"] = "saved", item[hk]
                    saved_names.append(item["name"])
                except ClientError as e:
                    if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                        raise
                    r["status"] = "not saved: already saved in my brands table"
        else:
            f = fresh_upd.get(it["brand_id"])
            if not f or f["before"] != it["before"] or f["after"] != it["after"] or f.get("image") != it.get("image") \
                    or f.get("image_before") != it.get("image_before"):
                r["status"] = "not saved: that brand changed since the preview"
            else:
                sets, conds, values = [], ["attribute_exists(brand_id)"], {}
                if it["after"] != (it["before"] or []) or it["remove"] or it["add"]:
                    sets.append("selling_ingredients = :a")
                    values[":a"] = it["after"]
                    if it["before"] is not None:
                        conds.append("selling_ingredients = :b")
                        values[":b"] = it["before"]
                    else:
                        conds.append("attribute_not_exists(selling_ingredients)")
                if it.get("image"):
                    sets.append("image = :img")
                    values[":img"] = it["image"]
                    if it.get("image_before"):       # replacing a logo from another host: only that exact one
                        conds.append("image = :oldimg")
                        values[":oldimg"] = it["image_before"]
                    else:
                        conds.append("attribute_not_exists(image)")   # never replace a logo on the brand's site
                try:
                    table.update_item(Key={"brand_id": it["brand_id"]}, UpdateExpression="SET " + ", ".join(sets),
                                      ConditionExpression=" AND ".join(conds), ExpressionAttributeValues=values)
                    r["status"] = "updated"
                    updated_names.append(it["name"])
                    applied_adds[it["brand_id"]] = set(it["after"])
                except ClientError as e:
                    if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                        raise
                    r["status"] = "not saved: that brand changed since the preview"
        counts[r["status"].split(":")[0]] += 1
    plan["applied_at"] = now().isoformat(timespec="seconds")
    write_json(INSERT_PLAN_FILE, plan)
    matches = load_matches()                         # what was added is done; the rest waits for next time
    for bid, done in applied_adds.items():
        if bid in matches:
            matches[bid]["add"] = {i: v for i, v in matches[bid]["add"].items() if i not in done}
    write_json(MATCHES_FILE, sorted((m for m in matches.values() if m["add"]), key=lambda m: (m["name"] or "").lower()))
    items, brands, _ = read_saved(table)
    save_existing(table_name, items, brands)        # so the next run skips what was just saved
    kept = save_history("insert")
    print(json.dumps({"table": table_name, "dry_run": False, "saved": counts["saved"], "updated": counts["updated"],
                      "history": kept,
                      "skipped": counts["skipped"], "not_saved": counts["not saved"],
                      "saved_names_first_20": saved_names[:20], "updated_names_first_20": updated_names[:20],
                      "brands_in_table_now": len(items), "plan_file": rel(INSERT_PLAN_FILE)}, ensure_ascii=False))


def save_history(what):
    """A dated copy of this run's brand files in data/history/ (see scripts/history.py)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import history
    files = [PLAN_FILE, NEW_FILE, MATCHES_FILE, IMAGES_FILE, INSERT_PLAN_FILE, BRANDS_FILE, REPORT_FILE]
    return rel(history.archive("brands", what, files=[str(f) for f in files], data_dir=BRANDS_DIR.parent))


def undo_rows(plan):
    """What undoing an applied preview does: delete the brands it saved, and put back the
    selling_ingredients and image of the brands it updated. Only rows that were really written."""
    out = []
    for r in plan.get("rows", []):
        it = r.get("item")
        if r.get("status") == "saved" and r.get("key"):
            out.append({"n": r["n"], "kind": "delete", "brand_id": r["key"], "name": it["name"],
                        "url": it["url"], "selling_ingredients": it["selling_ingredients"]})
        elif r.get("status") == "updated":
            out.append({"n": r["n"], "kind": "revert", "brand_id": it["brand_id"], "name": it["name"],
                        "now": it["after"], "back_to": it["before"],
                        "image_now": it.get("image"), "image_back_to": it.get("image_before")})
    return out


def cmd_undo(a):
    """Reverse an applied insert preview (insert_plan.json, or --plan from data/history). --dry-run shows it;
    --yes (only after I approve) does it. Every write is conditional: a brand is deleted, or put back, only
    if it is still exactly what that save left; anything I changed since is left alone and reported."""
    if a.dry_run == a.yes:
        fail(1, "pass exactly one of --dry-run (preview, writes nothing) or --yes (undoes, only after I approve)")
    path = Path(a.plan) if a.plan else INSERT_PLAN_FILE
    try:
        plan = json.loads(path.read_text())
    except (OSError, ValueError):
        fail(1, f"{rel(path)} is missing or unreadable")
    if not plan.get("applied_at"):
        fail(1, "that preview was never saved, so there is nothing to undo")
    if plan.get("undone_at"):
        fail(1, f"that save was already undone at {plan['undone_at']}")
    table, table_name = brand_table(a)
    if plan.get("table") != table_name:
        fail(1, f"that save was to '{plan.get('table')}', not '{table_name}'")
    key_schema(table, table_name)
    rows = undo_rows(plan)
    digest = hashlib.sha1(json.dumps(rows, sort_keys=True).encode()).hexdigest()
    if a.dry_run:
        plan["undo_hash"] = digest
        write_json(path, plan)
        print(json.dumps({"table": table_name, "dry_run": True, "plan_file": rel(path), "applied_at": plan["applied_at"],
                          "delete": sum(r["kind"] == "delete" for r in rows),
                          "revert": sum(r["kind"] == "revert" for r in rows),
                          "preview": rows[:40]}, ensure_ascii=False))
        return
    if plan.get("undo_hash") != digest:
        fail(1, "run `python3 scripts/brands.py undo --dry-run` first and approve its preview (or the file changed)")
    from botocore.exceptions import ClientError
    counts, skipped = Counter(), []
    for r in rows:
        if r["n"] in a.skip:
            counts["skipped"] += 1
            continue
        try:
            if r["kind"] == "delete":
                table.delete_item(Key={"brand_id": r["brand_id"]},
                                  ConditionExpression="#n = :n AND #u = :u AND selling_ingredients = :s",
                                  ExpressionAttributeNames={"#n": "name", "#u": "url"},
                                  ExpressionAttributeValues={":n": r["name"], ":u": r["url"], ":s": r["selling_ingredients"]})
                counts["deleted"] += 1
            else:
                sets, removes, conds, values = [], [], ["attribute_exists(brand_id)", "selling_ingredients = :now"], {":now": r["now"]}
                if r["back_to"] is None:
                    removes.append("selling_ingredients")
                else:
                    sets.append("selling_ingredients = :back")
                    values[":back"] = r["back_to"]
                if r["image_now"]:
                    conds.append("image = :imgnow")
                    values[":imgnow"] = r["image_now"]
                    if r["image_back_to"]:
                        sets.append("image = :imgback")
                        values[":imgback"] = r["image_back_to"]
                    else:
                        removes.append("image")
                expr = (("SET " + ", ".join(sets)) if sets else "") + ((" REMOVE " + ", ".join(removes)) if removes else "")
                table.update_item(Key={"brand_id": r["brand_id"]}, UpdateExpression=expr.strip(),
                                  ConditionExpression=" AND ".join(conds), ExpressionAttributeValues=values)
                counts["reverted"] += 1
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            counts["changed_since"] += 1
            skipped.append(r["name"])
    plan["undone_at"] = now().isoformat(timespec="seconds")
    plan["undo_result"] = dict(counts)
    write_json(path, plan)
    items, brands, _ = read_saved(table)
    save_existing(table_name, items, brands)
    kept = save_history("undo")
    print(json.dumps({"table": table_name, "dry_run": False, **{k: counts[k] for k in ("deleted", "reverted", "changed_since", "skipped")}, "left_alone_changed_since": skipped[:40],
                      "history": kept}, ensure_ascii=False))


# ---------- plan ----------
def load_ingredients(a):
    """My ingredient table (read-only scan) -> {name: [ingredient_id, ...]}, saved to ingredient_ids.json."""
    mp, loaded = env(a)
    region = mp.need(a.region or mp.env_region(), "region", "DB_REGION_NAME", a.env_file, loaded)
    table_name = mp.need(a.ingredient_table or os.getenv("INGREDIENT_TABLE"), "ingredient table", "INGREDIENT_TABLE",
                         a.env_file, loaded)
    if not mp.TABLE_RE.match(table_name):
        fail(1, f"invalid table name: {table_name}")
    import boto3
    rows = mp.table_rows(boto3.resource("dynamodb", region_name=region), table_name)
    ids = {}
    for r in rows:
        n, i = r.get("name"), r.get("ingredient_id")
        if isinstance(n, str) and n.strip() and isinstance(i, str) and i.strip():
            ids.setdefault(n.strip(), set()).add(i.strip())
    if not ids:
        fail(2, f"no ingredients with a name and an ingredient_id in '{table_name}'")
    ids = {n: sorted(v) for n, v in sorted(ids.items(), key=lambda x: x[0].lower())}
    write_json(IDS_FILE, ids)
    return ids


def load_ids():
    try:
        data = json.loads(IDS_FILE.read_text())
        assert isinstance(data, dict)
        return {n: v for n, v in data.items() if isinstance(v, list)}
    except (OSError, ValueError, AssertionError):
        fail(1, f"{rel(IDS_FILE)} is missing: run `python3 scripts/brands.py plan` first")


def load_catalog():
    """brands.json from earlier runs: {ingredient name: entry}. Missing = empty."""
    try:
        data = json.loads(BRANDS_FILE.read_text())
        return {e["ingredient"]: e for e in data["ingredients"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def head_word(name):
    """The ingredient's kind, for grouping similar ones together: 'Ancho Chili Powder' -> 'powder'."""
    words = norm(name).split()
    w = words[-1] if words else ""
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def missing(entry, today):
    """Why an ingredient with no brands yet is searched this run, or None."""
    if not entry or entry.get("status") not in STATUSES or not entry.get("searched_on"):
        return "never searched"                       # new in my table, or its scout failed last time
    if entry["status"] != "none_found":
        return None
    try:
        age = (today - datetime.fromisoformat(entry["searched_on"]).date()).days
    except ValueError:
        return "never searched"
    return "none found yet, try again" if age >= NONE_DAYS else None


def cmd_plan(a):
    if a.count is not None and not 1 <= a.count <= MAX_COUNT:
        fail(1, f"--count must be between 1 and {MAX_COUNT}")
    ids = load_ingredients(a)
    catalog, today = load_catalog(), now().date()
    reasons, skipped = {}, Counter()
    for name in ids:
        e = catalog.get(name)
        why = missing(e, today)
        if why:
            reasons[name] = why
        else:
            skipped["commodity" if e["status"] == "commodity" else
                    ("has_brands" if e["status"] == "found" else "none_found_recently")] += 1
    # with --count N: find N new brands. Search enough ingredients for that (about BRANDS_PER_INGREDIENT new
    # brands each): the ones with no brands first, then ones that already have some (oldest search first).
    more, held = [], 0
    if a.count:
        need = -(-a.count // BRANDS_PER_INGREDIENT)
        first = sorted(reasons, key=lambda n: ((catalog.get(n) or {}).get("searched_on") or "", n.lower()))
        if len(first) > need:
            held = len(first) - need                      # still missing; searched in a later run
            for n in first[need:]:
                del reasons[n]
        more = sorted((n for n in ids if n not in reasons and (catalog.get(n) or {}).get("status") == "found"),
                      key=lambda n: catalog[n].get("searched_on") or "")[:max(0, need - len(reasons))]
        for n in more:
            reasons[n] = "look for more"
            skipped["has_brands"] -= 1
    todo = list(reasons)
    todo.sort(key=lambda n: (head_word(n), n.lower()))   # similar ingredients share a scout and its searches
    for old in list(GROUPS_DIR.glob("group-*.json")) + list(RESEARCH_DIR.glob("scout-*.json")):
        old.unlink()
    groups = (len(todo) + GROUP_SIZE - 1) // GROUP_SIZE
    for k in range(1, groups + 1):
        mine = todo[(k - 1) * GROUP_SIZE:k * GROUP_SIZE]
        known = {n: [b["brand"] for b in catalog[n]["brands"]] for n in mine if catalog.get(n, {}).get("brands")}
        quota = -(-a.count * len(mine) // len(todo)) if a.count else None   # this group's share of the count
        write_json(group_file(k), {"group": k, "ingredients": mine, "known_brands": known, "brand_quota": quota})
    RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
    write_json(PLAN_FILE, {"created_at": now().isoformat(timespec="seconds"), "groups": groups, "count": a.count,
                           "ingredients": len(ids), "searching": len(todo), "per_group": GROUP_SIZE})
    print(json.dumps({"ingredients": len(ids), "searching": len(todo), "groups": groups, "per_group": GROUP_SIZE,
                      "waves": (groups + 19) // 20, "why": dict(Counter(reasons[n] for n in todo)),
                      "count": a.count, "missing_ingredients": sum(r != "look for more" for r in reasons.values()),
                      "missing_left_for_later": held,
                      "looking_for_more": len(more), "not_searched": {k: v for k, v in skipped.items() if v},
                      "files": f"{rel(GROUPS_DIR)}/group-1..{groups}.json" if groups else None}))


# ---------- check ----------
def blocked_lists():
    """criteria.md, section "## Brands": bullets under "### Never use: parent companies" and
    "### Never use: store brands" (comma-separated names)."""
    out = {"parent": set(), "store": set()}
    try:
        text = CRITERIA_FILE.read_text()
    except OSError:
        return out
    section, part = False, None
    for line in text.splitlines():
        if line.startswith("## "):
            section = line.strip().lower() == "## brands"
            part = None
        elif section and line.startswith("### "):
            h = line.lower()
            part = "parent" if "parent compan" in h else ("store" if "store brand" in h else None)
        elif section and part and line.lstrip().startswith("- "):
            for name in re.sub(r"\(.*?\)", "", line.lstrip()[2:]).split(","):
                if norm(name):
                    out[part].add(norm(name))
    return out


def url_ok(u):
    if not isinstance(u, str) or len(u) > 500:
        return False
    p = urlparse(u.strip())
    return p.scheme in ("http", "https") and bool(p.hostname) and "." in p.hostname


def main_url(u):
    """The main URL (home page) of any URL: https://www.example.com/shop/x?y=1 -> https://www.example.com/"""
    p = urlparse(u.strip())
    host = (p.hostname or "").lower()
    port = f":{p.port}" if p.port and p.port not in (80, 443) else ""
    return f"{p.scheme.lower()}://{host}{port}/"


def host_of(u):
    h = (urlparse(u).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def named_in(text, names):
    t = f" {norm(text)} "
    return next((n for n in names if f" {n} " in t), None)


def clean_brand(b, blocked):
    """(brand, None) or (None, why)."""
    if not isinstance(b, dict):
        return None, "not an object"
    extra, missing = set(b) - FIELDS, FIELDS - set(b)
    if extra or missing:
        return None, f"fields must be exactly {', '.join(sorted(FIELDS))}"
    for f, n in (("brand", 80), ("product_name", 150), ("owner", 150), ("evidence", 300)):
        if not isinstance(b[f], str) or not b[f].strip() or len(b[f]) > n:
            return None, f"{f} must be text of 1-{n} characters"
    for f in ("website", "about_url", "product_url"):
        if not url_ok(b[f]):
            return None, f"{f} must be an http(s) URL"
    if b["size"] not in SIZES:
        return None, f"size must be one of {', '.join(SIZES)}"
    if b["us_online"] is not True:
        return None, "not buyable online in the US"
    if b["parent_company"] not in (None, ""):
        return None, f"owned by {str(b['parent_company'])[:60]}"
    wtb = b["where_to_buy"]
    if not isinstance(wtb, list) or not 1 <= len(wtb) <= 6 or not all(isinstance(x, str) and 0 < len(x) <= 60 for x in wtb):
        return None, "where_to_buy must list 1-6 places"
    site = host_of(b["website"])
    if any(m in site for m in MARKETPLACES):
        return None, "website must be the brand's own site, not a store or marketplace"
    if host_of(b["about_url"]) != site:
        return None, "about_url must be on the brand's own website"
    hit = named_in(b["brand"], blocked["store"])
    if hit:
        return None, f"store brand ({hit})"
    hit = named_in(f"{b['brand']} {b['owner']}", blocked["parent"])
    if hit:
        return None, f"owned by a blocked parent company ({hit})"
    out = {f: (b[f].strip() if isinstance(b[f], str) else b[f]) for f in FIELDS}
    out["parent_company"] = None
    out["where_to_buy"] = [x.strip() for x in wtb]
    out["main_url"] = main_url(out["website"])                 # the brand's home page (website and about_url)
    out["product_main_url"] = main_url(out["product_url"])     # where the product is sold (brand site or a retailer)
    return out, None


def is_public(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return None
    return all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


_slots, _lock = {}, threading.Lock()


def slot(host):
    with _lock:
        return _slots.setdefault(host, threading.Semaphore(PER_HOST))


def open_url(u):
    """ok | blocked (the site refuses scripts: unverified) | gone (doesn't exist)."""
    host = (urlparse(u).hostname or "").lower()
    pub = is_public(host)
    if pub is None:
        return "gone", "host not found"
    if not pub:
        return "gone", "private address (refused)"
    req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    with slot(host):
        try:
            with urllib.request.urlopen(req, timeout=URL_TIMEOUT) as resp:
                resp.read(READ_BYTES)
                if urlparse(resp.geturl()).path.strip("/") == "" and urlparse(u).path.strip("/") != "" \
                        and host_of(resp.geturl()) == host_of(u):
                    return "gone", "redirected to the homepage"
                return "ok", ""
        except urllib.error.HTTPError as e:
            return ("gone", f"http {e.code}") if e.code in (404, 410) else ("blocked", f"http {e.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            return "blocked", type(e).__name__
        finally:
            time.sleep(0.3)


# ---------- logos ----------
class LogoFinder(HTMLParser):
    """Logo candidates on a brand's home page, best first: schema.org logo, og:logo, an <img> named logo,
    apple-touch-icon, then the site icon."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = {k: [] for k in ("ld", "og", "img", "touch", "icon")}
        self._ld, self._buf = False, []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script" and "ld+json" in a.get("type", ""):
            self._ld, self._buf = True, []
        elif tag == "meta" and a.get("property", a.get("name", "")).lower() == "og:logo":
            self.found["og"].append(a.get("content", ""))
        elif tag == "img":
            label = " ".join(a.get(k, "") for k in ("class", "id", "alt", "src", "data-src")).lower()
            src = a.get("src") or a.get("data-src") or (a.get("srcset", "").split(",")[0].split(" ")[0])
            if "logo" in label and src:
                self.found["img"].append(src)
        elif tag == "link":
            rel = a.get("rel", "").lower()
            if "apple-touch-icon" in rel:
                self.found["touch"].append(a.get("href", ""))
            elif "icon" in rel.split():
                self.found["icon"].append(a.get("href", ""))

    def handle_data(self, data):
        if self._ld:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._ld:
            self._ld = False
            try:
                self._walk(json.loads("".join(self._buf)))
            except ValueError:
                pass

    def _walk(self, v):
        if isinstance(v, list):
            for x in v:
                self._walk(x)
        elif isinstance(v, dict):
            logo = v.get("logo")
            if isinstance(logo, str):
                self.found["ld"].append(logo)
            elif isinstance(logo, dict) and isinstance(logo.get("url"), str):
                self.found["ld"].append(logo["url"])
            for k in ("@graph", "publisher", "brand", "organization"):
                if k in v:
                    self._walk(v[k])

    def candidates(self, base):
        out = []
        for k in ("ld", "og", "img", "touch", "icon"):
            for u in self.found[k]:
                u = encode_url(urljoin(base, u.strip()))
                if url_ok(u) and u not in out:
                    out.append(u)
        return out[:6]


def encode_url(u):
    """Percent-encode spaces and other unsafe characters (e.g. 'Son logo-02 1.png'); keeps existing %XX."""
    return quote(u, safe=":/?#[]@!$&'()*+,;=%~")


def fetch(u, accept, limit):
    """(body or None, content type, final URL, note), public addresses only."""
    host = (urlparse(u).hostname or "").lower()
    if is_public(host) is not True:
        return None, "", u, "not a public address"
    req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": accept})
    with slot(host):
        try:
            with urllib.request.urlopen(req, timeout=URL_TIMEOUT) as resp:
                return resp.read(limit), (resp.headers.get_content_type() or ""), resp.geturl(), ""
        except urllib.error.HTTPError as e:
            return None, "", u, f"http {e.code}"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, HTTPException) as e:
            return None, "", u, type(e).__name__
        finally:
            time.sleep(0.3)


def own_site(u, site):
    """True if URL u is on the brand's own website (the same host, or a subdomain either way)."""
    a, b = host_of(u), host_of(site)
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def unwrap(u):
    """WordPress serves images through i0/i1/i2.wp.com/<site>/<path>: the original is https://<site>/<path>."""
    p = urlparse(u)
    if re.fullmatch(r"i\d\.wp\.com", (p.hostname or "").lower()) and p.path.count("/") >= 2:
        return "https://" + p.path.lstrip("/")
    return u


def find_logo(site):
    """The brand's logo image URL from its home page, on the brand's own website and checked to really be
    an image; or None. Logos served from another host (a CDN, a site builder) are skipped."""
    body, ctype, final, note = fetch(site, "text/html,*/*", LOGO_PAGE_BYTES)
    if not body or "html" not in ctype:
        return None
    finder = LogoFinder()
    try:
        finder.feed(body.decode("utf-8", errors="replace"))
    except Exception:  # broken HTML: keep what was found
        pass
    for u in finder.candidates(final):
        u = unwrap(u)
        if not (own_site(u, site) or own_site(u, final)):
            continue
        img, itype, ifinal, _ = fetch(u, "image/*", 2048)
        if img and (own_site(ifinal, site) or own_site(ifinal, final)) and \
                (itype.startswith("image/") or img.lstrip()[:5] in (b"<svg ", b"<?xml")):
            return ifinal
    return None


def find_logos(sites, max_seconds):
    """{site: logo URL or None} for each site, in parallel, within max_seconds (the rest are left out)."""
    out, started, stop = {}, time.monotonic(), threading.Event()

    def work(site):
        return site, (None if stop.is_set() else ("ok", find_logo(site)))

    with ThreadPoolExecutor(URL_WORKERS) as pool:
        for f in as_completed([pool.submit(work, x) for x in sites]):
            site, res = f.result()
            if res is not None:
                out[site] = res[1]
            if time.monotonic() - started > max_seconds:
                stop.set()
    return out


def check_urls(urls, max_seconds):
    results, started, stop = {}, time.monotonic(), threading.Event()

    def work(u):
        return u, (None if stop.is_set() else open_url(u))

    with ThreadPoolExecutor(URL_WORKERS) as pool:
        for f in as_completed([pool.submit(work, u) for u in urls]):
            u, res = f.result()
            if res is not None:
                results[u] = res
            if time.monotonic() - started > max_seconds:
                stop.set()
    return results, stop.is_set()


def load_images():
    try:
        return {m["brand_id"]: m for m in json.loads(IMAGES_FILE.read_text()) if isinstance(m, dict) and m.get("brand_id")}
    except (OSError, ValueError, TypeError):
        return {}


def load_saved_brands():
    try:
        return json.loads(EXISTING_FILE.read_text())["brands"]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def load_matches():
    try:
        return {m["brand_id"]: m for m in json.loads(MATCHES_FILE.read_text()) if isinstance(m, dict) and m.get("brand_id")}
    except (OSError, ValueError, TypeError):
        return {}


def cmd_check(a):
    try:
        plan = json.loads(PLAN_FILE.read_text())
    except (OSError, ValueError):
        fail(1, "run `python3 scripts/brands.py plan` first")
    if a.groups != plan.get("groups"):
        fail(1, f"--groups must be {plan.get('groups')}, the number of groups plan made")
    blocked = blocked_lists()
    saved_names, saved_sites, synced_at = load_existing()
    ids, today = load_ids(), now().date().isoformat()
    # the catalog: every ingredient still in my table, with what earlier runs found
    catalog = {n: e for n, e in load_catalog().items() if n in ids}
    for n in ids:
        catalog.setdefault(n, {"ingredient": n, "status": "not_searched", "searched_on": None, "note": "", "brands": []})
    if BRANDS_FILE.is_file():
        PREVIOUS_FILE.write_bytes(BRANDS_FILE.read_bytes())
    failed, rejected, searched, fresh, saved_found = [], [], set(), [], []
    for k in range(1, a.groups + 1):
        try:
            mine = json.loads(group_file(k).read_text())["ingredients"]
        except (OSError, ValueError, KeyError, TypeError):
            fail(1, f"{rel(group_file(k))} is missing: run `python3 scripts/brands.py plan` again")
        try:
            data = json.loads(scout_file(k).read_text())
        except FileNotFoundError:
            failed.append({"group": k, "why": "no file"})
            continue
        except ValueError as e:
            failed.append({"group": k, "why": f"not valid JSON: {e}"[:200]})
            continue
        rows = data.get("ingredients") if isinstance(data, dict) and data.get("group") == k else None
        if not isinstance(rows, list):
            failed.append({"group": k, "why": f'expected {{"group": {k}, "ingredients": [...]}}'})
            continue
        by_name = {n.lower(): n for n in mine if n in catalog}
        for row in rows:
            name = by_name.get(str(row.get("ingredient", "")).lower()) if isinstance(row, dict) else None
            if name is None:
                rejected.append({"group": k, "ingredient": str(row.get("ingredient") if isinstance(row, dict) else row)[:80],
                                 "brand": None, "why": "ingredient isn't in this scout's group"})
                continue
            if name in searched:
                rejected.append({"group": k, "ingredient": name, "brand": None, "why": "ingredient listed twice"})
                continue
            status, brands = row.get("status"), row.get("brands") or []
            if status not in STATUSES or not isinstance(brands, list):
                rejected.append({"group": k, "ingredient": name, "brand": None,
                                 "why": f"status must be one of {', '.join(STATUSES)}, with a brands list"})
                continue
            searched.add(name)
            entry = catalog[name]
            entry.update(status=status, searched_on=today, note=str(row.get("note") or "")[:300])
            seen = {norm(b["brand"]) for b in entry["brands"]}
            added = 0
            for b in brands if status == "found" else []:
                clean, why = clean_brand(b, blocked)
                label = b.get("brand") if isinstance(b, dict) else None
                if clean and norm(clean["brand"]) in seen:
                    why, clean = "already found for this ingredient", None
                elif clean and (norm(clean["brand"]) in saved_names or host_of(clean["website"]) in saved_sites):
                    sb = saved_names.get(norm(clean["brand"])) or saved_sites.get(host_of(clean["website"]))
                    new_ids = set(ids.get(name, [])) - set(sb.get("selling_ingredients") or [])
                    if sb.get("brand_id") and new_ids:      # a saved brand that also sells this: add it to that brand
                        seen.add(norm(clean["brand"]))
                        saved_found.append((sb, name, clean))
                        continue
                    why, clean = "already saved in my brands table" + (
                        " (and this ingredient is already on it)" if sb.get("brand_id") else " (no brand_id)"), None
                elif clean and added >= MAX_BRANDS:
                    why, clean = f"more than {MAX_BRANDS} new brands for one ingredient in one run", None
                if why:
                    rejected.append({"group": k, "ingredient": name, "brand": str(label)[:80] if label else None, "why": why})
                    continue
                seen.add(norm(clean["brand"]))
                clean["found_on"] = today
                fresh.append((entry, clean))
                added += 1

    # open only the pages of brands found in this run (earlier ones were checked when they were found)
    url_note = "skipped (--no-url-check)"
    if not a.no_url_check:
        urls = sorted({b[f] for _, b in fresh for f in ("website", "about_url", "product_url")}
                      | {b["product_url"] for _, _, b in saved_found})
        results, stopped = check_urls(urls, a.max_seconds)
        url_note = f"{len(results)} of {len(urls)} new pages opened" + (" (stopped for time)" if stopped else "")
    matches = load_matches()                       # saved brands found selling more of my ingredients (cumulative)
    matched_now = 0
    for sb, name, b in saved_found:
        r = None if a.no_url_check else results.get(b["product_url"])
        if r and r[0] == "gone":
            rejected.append({"group": None, "ingredient": name, "brand": b["brand"],
                             "why": f"page doesn't exist (product_url: {r[1]})"})
            continue
        m = matches.setdefault(sb["brand_id"], {"brand_id": sb["brand_id"], "name": sb["name"], "add": {}})
        for i in ids.get(name, []):
            if i not in m["add"] and i not in (sb.get("selling_ingredients") or []):
                m["add"][i] = {"ingredient": name, "product_url": b["product_url"], "found_on": today}
                matched_now += 1
    write_json(MATCHES_FILE, sorted(matches.values(), key=lambda m: (m["name"] or "").lower()))
    kept, count, counted = 0, plan.get("count"), set()
    for entry, b in fresh:
        if not a.no_url_check:
            res = {f: results.get(b[f]) for f in ("website", "about_url", "product_url")}
            gone = [f"{f}: {r[1]}" for f, r in res.items() if r and r[0] == "gone"]
            if gone:
                rejected.append({"group": None, "ingredient": entry["ingredient"], "brand": b["brand"],
                                 "why": "page doesn't exist (" + "; ".join(gone) + ")"})
                continue
            b["verified"] = all(r and r[0] == "ok" for r in res.values())
        if count and norm(b["brand"]) not in counted and len(counted) >= count:
            rejected.append({"group": None, "ingredient": entry["ingredient"], "brand": b["brand"],
                             "why": f"over this run's count of {count} new brands"})
            continue
        counted.add(norm(b["brand"]))       # a brand found for several of my ingredients counts once
        entry["brands"].append(b)
        kept += 1

    # logos ("image"): for the brands waiting to be saved, and for saved brands that have none yet
    logo_note, logos_found = "skipped (--no-url-check)", 0
    images = load_images()
    if not a.no_url_check:
        def stale(tried):
            return not tried or (now().date() - datetime.fromisoformat(tried).date()).days >= LOGO_RETRY_DAYS
        for e in catalog.values():                  # a logo found earlier on another host doesn't count
            for b in e["brands"]:
                if b.get("image") and not own_site(b["image"], b["main_url"]):
                    b["image"], b["logo_tried_on"] = None, None
        waiting = {b["main_url"] for e in catalog.values() for b in e["brands"]
                   if not b.get("image") and stale(b.get("logo_tried_on"))}
        saved_need = [b for b in load_saved_brands() if b.get("brand_id") and b["main_urls"]
                      and (not b.get("image") or not any(own_site(b["image"], u) for u in b["main_urls"]))
                      and b["brand_id"] not in {k for k, v in images.items() if v.get("image")}
                      and stale((images.get(b["brand_id"]) or {}).get("tried_on"))][:SAVED_LOGOS_PER_RUN]
        sites = sorted(waiting | {b["main_urls"][0] for b in saved_need})
        logos = find_logos(sites, max(60, a.max_seconds // 2))
        for e in catalog.values():
            for b in e["brands"]:
                if b["main_url"] in logos:
                    b["logo_tried_on"] = today
                    if logos[b["main_url"]]:
                        b["image"] = logos[b["main_url"]]
        for b in saved_need:
            site = b["main_urls"][0]
            if site in logos:
                images[b["brand_id"]] = {"brand_id": b["brand_id"], "name": b["name"], "image": logos[site],
                                         "replaces": b.get("image"), "tried_on": today}
        write_json(IMAGES_FILE, sorted(images.values(), key=lambda m: (m["name"] or "").lower()))
        logos_found = sum(bool(v) for v in logos.values())
        logo_note = f"{logos_found} logos found on {len(logos)} of {len(sites)} sites"

    # brands saved to my table since they were found leave the catalog; the table has them now
    now_saved = 0
    for e in catalog.values():
        before = len(e["brands"])
        e["brands"] = [b for b in e["brands"] if norm(b["brand"]) not in saved_names and host_of(b["website"]) not in saved_sites]
        now_saved += before - len(e["brands"])
        e["brands"].sort(key=lambda b: (not b.get("verified", False), SIZES.index(b["size"]), b["brand"].lower()))
        if e["status"] == "none_found" and e["brands"]:
            e["status"] = "found"                         # nothing new this time, but earlier brands still stand
        if e["status"] == "found" and not e["brands"] and e["ingredient"] in searched:
            e["status"], e["note"] = "none_found", (e["note"] + " (no new brand passed the checks)").strip()

    rows = sorted(catalog.values(), key=lambda e: e["ingredient"].lower())
    counts = Counter(e["status"] for e in rows)
    all_brands = [b for e in rows for b in e["brands"]]
    # one entry per brand not in my brands table: {name, url (its main URL), selling_ingredients (my ingredient_ids)}
    new_brands = {}
    for e in rows:
        for b in e["brands"]:
            nb = new_brands.setdefault(norm(b["brand"]), {"name": b["brand"], "url": b["main_url"].rstrip("/"),
                                                          "selling_ingredients": [], "image": b.get("image")})
            nb["image"] = nb["image"] or b.get("image")
            for i in ids.get(e["ingredient"], []):
                if i not in nb["selling_ingredients"]:
                    nb["selling_ingredients"].append(i)
    new_brands = sorted((nb for nb in new_brands.values() if nb["selling_ingredients"]), key=lambda x: x["name"].lower())
    totals = {"ingredients": len(rows), "searched_this_run": len(searched),
              "found": counts["found"], "commodity": counts["commodity"], "none_found": counts["none_found"],
              "never_searched": counts["not_searched"],
              "brands_found_this_run": kept, "new_brands_this_run": len(counted), "count": count, "brands_waiting_to_save": len(all_brands),
              "distinct_brands": len({norm(b["brand"]) for b in all_brands}),
              "by_size": dict(Counter(b["size"] for b in all_brands)),
              "unverified": sum(not b.get("verified", True) for b in all_brands),
              "removed_now_saved": now_saved,
              "saved_brand_matches_this_run": matched_now,
              "new_brands_with_image": 0,
              "saved_brands_with_logo_to_add": sum(bool(v.get("image")) for v in images.values()),
              "saved_brands_with_ingredients_to_add": sum(bool(m["add"]) for m in matches.values()),
              "already_saved_skipped": sum(r["why"].startswith("already saved") for r in rejected),
              "rejected": len(rejected), "failed_groups": len(failed)}
    totals["new_brands_with_image"] = sum(bool(nb["image"]) for nb in new_brands)
    out = {"created_at": now().isoformat(timespec="seconds"), "groups": a.groups, "url_check": url_note, "logos": logo_note,
           "totals": totals, "ingredients": rows, "rejected": rejected, "failed_groups": failed,
           "main_urls": sorted({u for b in all_brands for u in (b["main_url"], b["product_main_url"])}),
           "saved_brands_synced_at": synced_at, "new_brands": new_brands}
    write_json(BRANDS_FILE, out)
    write_report(out)
    write_json(NEW_FILE, new_brands)
    SITES_FILE.write_text("".join(f"{u}\n" for u in sorted({b["main_url"] for b in all_brands})))
    print(json.dumps({**totals, "url_check": url_note, "logos": logo_note,
                      "rejected_reasons": Counter(r["why"].split(" (")[0] for r in rejected).most_common(8),
                      "failed_groups_list": failed, "new_brands": len(new_brands),
                      "sample_this_run": [{"ingredient": e["ingredient"], "brand": b["brand"], "size": b["size"],
                                           "product": b["product_name"], "where_to_buy": b["where_to_buy"],
                                           "verified": b.get("verified", True)}
                                          for e, b in fresh if b in e["brands"]][:15],
                      "new_brands_file": rel(NEW_FILE), "main_urls": len(out["main_urls"]),
                      "brand_sites": len({b["main_url"] for b in all_brands}), "brands_file": rel(BRANDS_FILE),
                      "sites_file": rel(SITES_FILE), "report": rel(REPORT_FILE)}, ensure_ascii=False))


def write_report(out):
    def esc(t):
        return str(t).replace("|", "\\|").replace("\n", " ")
    t = out["totals"]
    lines = [f"# Independent ingredient brands ({out['created_at']})", "",
             f"{t['found']} of {t['ingredients']} ingredients have brands not yet in my table: {t['brands_waiting_to_save']} "
             f"({t['distinct_brands']} distinct; by size {t['by_size']}; {t['brands_found_this_run']} found this run). "
             f"{t['commodity']} commodity basics, {t['none_found']} with none found, {t['never_searched']} never searched. "
             f"Searched this run: {t['searched_this_run']}. URL check: {out['url_check']}.", "",
             "| Ingredient | Brand | Size | Product | Owner | Where to buy | Notes |", "|---|---|---|---|---|---|---|"]
    for e in out["ingredients"]:
        for b in e["brands"]:
            notes = ", ".join(x for x in (f"found {b.get('found_on')}", "" if b.get("verified", True) else "unverified") if x)
            lines.append(f"| {esc(e['ingredient'])} | [{esc(b['brand'])}]({b['main_url']}) | {b['size']} | "
                         f"[{esc(b['product_name'])}]({b['product_url']}) | {esc(b['owner'])} | "
                         f"{esc(', '.join(b['where_to_buy']))} | {notes} |")
    none = [e["ingredient"] for e in out["ingredients"] if e["status"] in ("none_found", "not_searched") and not e["brands"]]
    if none:
        lines += ["", f"## No brands ({len(none)})", "", ", ".join(none)]
    BRANDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text("\n".join(lines) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("sync", help="brands already saved in my brands table (read-only scan)")
    p.add_argument("--env-file", help="path to a .env file (default: project folder, then current folder)")
    p.add_argument("--region")
    p.add_argument("--brand-table")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("insert", help="new_brands.json -> my brands table: --dry-run previews, --yes saves (after approval)")
    p.add_argument("--env-file", help="path to a .env file (default: project folder, then current folder)")
    p.add_argument("--region")
    p.add_argument("--brand-table")
    p.add_argument("--dry-run", action="store_true", help="preview: check every brand, write nothing to the table")
    p.add_argument("--yes", action="store_true", help="save the approved preview")
    p.add_argument("--skip", type=int, action="append", default=[], metavar="N", help="leave out brand N (repeatable)")
    p.set_defaults(fn=cmd_insert)
    p = sub.add_parser("undo", help="reverse an applied insert: --dry-run previews, --yes undoes (after approval)")
    p.add_argument("--env-file", help="path to a .env file (default: project folder, then current folder)")
    p.add_argument("--region")
    p.add_argument("--brand-table")
    p.add_argument("--plan", help="an insert_plan.json from data/history/ (default: the latest one)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--skip", type=int, action="append", default=[], metavar="N", help="leave out row N (repeatable)")
    p.set_defaults(fn=cmd_undo)
    p = sub.add_parser("plan", help="my ingredient table (read-only) -> ingredient_ids.json and scout groups")
    p.add_argument("--env-file", help="path to a .env file (default: project folder, then current folder)")
    p.add_argument("--region")
    p.add_argument("--ingredient-table")
    p.add_argument("--count", type=int, help="find N new brands (matched to my ingredients) this run")
    p.set_defaults(fn=cmd_plan)
    p = sub.add_parser("check", help="validate and URL-check the scouts' files -> brands.json, report.md")
    p.add_argument("--groups", type=int, required=True)
    p.add_argument("--no-url-check", action="store_true", help="don't open the websites (testing only)")
    p.add_argument("--max-seconds", type=int, default=600)
    p.set_defaults(fn=cmd_check)
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except SystemExit:
        raise
    except Exception as e:  # AWS problems get a short, clear message instead of a traceback
        from botocore.exceptions import BotoCoreError, ClientError
        if isinstance(e, ClientError):
            code = e.response["Error"]["Code"]
            fail(2 if code == "ResourceNotFoundException" else 3,
                 "the brand table was not found in this region" if code == "ResourceNotFoundException"
                 else f"AWS error ({code}); re-running is safe")
        if isinstance(e, BotoCoreError):
            fail(3, f"{type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
