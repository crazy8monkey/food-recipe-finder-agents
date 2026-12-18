#!/usr/bin/env python3
"""
Insert recipes from data/recipes/recipes.json into a DynamoDB table you name.

    python3 scripts/insert_recipes.py -i         # preview, ask, then insert (table/region from .env)
    python3 scripts/insert_recipes.py            # insert without asking
    python3 scripts/insert_recipes.py --table recipe_list --region us-east-1
    python3 scripts/insert_recipes.py --table recipe_list_dev --file data/recipes/recipes.json --dry-run

What it does
  1. validates every item in the file ({"name", "url", "blogger"})
  2. checks the table exists and is keyed on `recipe_id`
  3. scans the table's existing URLs and skips duplicates (www / http vs https /
     trailing slash / tracking params are ignored when comparing)
  4. inserts each new recipe with the same shape as upload_new_recipe
     (hidden: visible=False) plus updated_at (ISO 8601 UTC, e.g. 2026-12-17T14:05:09Z),
     never overwriting an existing item
  5. appends the saved URLs to data/recipes/existing_urls.txt (if that file exists)
  6. prints a JSON summary on stdout

AWS credentials come from the normal boto3 sources (env vars, ~/.aws, a role).
For DynamoDB Local, set AWS_ENDPOINT_URL. Exit codes: 0 ok, 1 bad input,
2 table problem, 3 AWS error.

Using your own script instead: keep this command line (--table, --region, --file,
--dry-run) and print a JSON object with the same keys as the summary below.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
import uuid
from urllib.parse import parse_qsl, urlencode, urlparse

try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("error: python-dotenv is not installed. Run: pip install -r requirements.txt")

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"  # repo root
DATA_DIR = Path(__file__).resolve().parent.parent / "data"  # generated files (gitignored)
RECIPES_DIR = DATA_DIR / "recipes"
URLS_PATH = RECIPES_DIR / "existing_urls.txt"
REGION_VARS = ("DB_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION")


def env_candidates(explicit=None):
    """Where to look for .env, in order: --env-file, repo root, current folder."""
    paths = [Path(explicit).expanduser()] if explicit else []
    paths += [ENV_PATH, Path.cwd() / ".env"]
    seen, out = set(), []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def load_env(explicit=None):
    """Load every .env found (first one wins per variable; real env vars win over all)."""
    loaded = []
    for p in env_candidates(explicit):
        if p.is_file():
            load_dotenv(p, override=False)
            loaded.append(p)
    return loaded


def env_region():
    return next((os.environ[k] for k in REGION_VARS if os.environ.get(k)), None)


def missing(what, var, explicit, loaded):
    looked = ", ".join(str(p) for p in env_candidates(explicit))
    found = ", ".join(str(p) for p in loaded) or "none found"
    raise SystemExit(
        f"error: {what} is not set. Add {var}=... to your .env, or pass the flag.\n"
        f"  looked for .env in: {looked}\n  loaded: {found}"
    )


def require_region(region, explicit=None, loaded=()):
    return region or missing("region", "DB_REGION_NAME", explicit, loaded)


TABLE_RE = re.compile(r"^[A-Za-z0-9_.-]{3,255}$")
MAX_ITEMS = 100
_TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref"}


def normalize_url(url) -> str:
    """Comparison key only (never stored): host/path?real-params, lowercased."""
    if not url or not isinstance(url, str):
        return ""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return url.strip().lower().rstrip("/")
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/").lower()
    kept = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")
    )
    query = f"?{urlencode(kept)}" if kept else ""
    return f"{host}{path}{query}"


def clean_item(raw):
    """Return {"name","url","blogger"} or None if the item is invalid."""
    if not isinstance(raw, dict):
        return None
    name, url, blogger = raw.get("name"), raw.get("url"), raw.get("blogger")
    if not all(isinstance(v, str) for v in (name, url, blogger)):
        return None
    name, url, blogger = name.strip(), url.strip(), blogger.strip()
    if not name or not blogger or len(name) > 200 or len(blogger) > 200:
        return None
    if "\n" in name or "\n" in blogger:
        return None
    if len(url) > 2000 or re.search(r"\s", url) or not re.match(r"^https?://[^/\s]+", url):
        return None
    if not normalize_url(url):
        return None
    return {"name": name, "url": url, "blogger": blogger}


def plan(items, known_keys):
    """Split items into (to_save, duplicate_names, invalid_labels). Pure function."""
    known = set(known_keys)
    to_save, dupes, invalid = [], [], []
    for raw in items:
        item = clean_item(raw)
        if item is None:
            label = raw.get("name") if isinstance(raw, dict) and isinstance(raw.get("name"), str) else "?"
            invalid.append(label[:80] or "?")
            continue
        key = normalize_url(item["url"])
        if key in known:
            dupes.append(item["name"])
            continue
        known.add(key)  # also catches repeats inside the file
        to_save.append(item)
    return to_save, dupes, invalid


def utc_now_iso() -> str:
    """ISO 8601 UTC, whole seconds, Z suffix: 2026-12-17T14:05:09Z (sorts correctly as text)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_item(name: str, url: str, blogger: str) -> dict:
    """Same shape as upload_new_recipe(), plus updated_at. New recipes start hidden."""
    return dict(
        recipe_id=str(uuid.uuid4()),
        name=name,
        url=url,
        image="",
        visible=False,
        remove=False,
        image_width=0,
        image_height=0,
        attribution=blogger,
        categories=[],
        ingredients=[],
        updated_at=utc_now_iso(),
    )


def load_known_keys(table) -> set:
    """Normalized URLs of every item in the table (paginated scan)."""
    keys = set()
    kwargs = {"ProjectionExpression": "#u", "ExpressionAttributeNames": {"#u": "url"}}
    while True:
        resp = table.scan(**kwargs)
        for it in resp.get("Items", []):
            k = normalize_url(it.get("url"))
            if k:
                keys.add(k)
        if "LastEvaluatedKey" not in resp:
            return keys
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def append_urls(path, urls):
    """Add newly saved URLs to data/recipes/existing_urls.txt (only if it exists, skipping ones already listed)."""
    path = Path(path)
    if not urls or not path.is_file():
        return 0
    text = path.read_text()
    have = {line.strip() for line in text.splitlines()}
    new = [u for u in urls if u not in have]
    if new:
        with open(path, "a") as f:
            f.write(("" if not text or text.endswith("\n") else "\n") + "".join(u + "\n" for u in new))
    return len(new)


def fail(code: int, message: str):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


def check_key_schema(table):
    from botocore.exceptions import ClientError

    try:
        names = [k["AttributeName"] for k in table.key_schema]  # lazy-loads DescribeTable
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("AccessDeniedException", "AccessDenied"):
            print("warning: no permission to DescribeTable; skipping key check", file=sys.stderr)
            return
        raise
    if names != ["recipe_id"]:
        fail(2, f"table is keyed on {names}, expected ['recipe_id']. Edit build_item() for your schema.")


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file")
    explicit = pre.parse_known_args(argv)[0].env_file
    loaded = load_env(explicit)  # real environment variables win over .env files
    ap = argparse.ArgumentParser(description="Insert data/recipes/recipes.json into a DynamoDB table.")
    ap.add_argument("--table", default=os.getenv("RECIPE_TABLE"))
    ap.add_argument("--file", default=str(RECIPES_DIR / "recipes.json"))
    ap.add_argument("--region", default=env_region())
    ap.add_argument("--urls-file", default=str(URLS_PATH), help="list to append saved URLs to (default: data/recipes/existing_urls.txt in the repo root)")
    ap.add_argument("--env-file", help="path to a .env file (default: repo root, then current folder)")
    ap.add_argument("--dry-run", action="store_true", help="check and report, write nothing")
    ap.add_argument("-i", "--interactive", action="store_true",
                    help="preview what would be inserted, then ask before writing (for your terminal)")
    a = ap.parse_args(argv)

    if not a.table or a.table == "CHANGE-ME":
        missing("table", "RECIPE_TABLE", explicit, loaded)
    a.region = require_region(a.region, explicit, loaded)
    if not TABLE_RE.match(a.table):
        fail(1, "invalid table name")
    try:
        with open(a.file) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        fail(1, f"can't read {a.file}: {e}")
    if not isinstance(data, list) or not data:
        fail(1, f"{a.file} must be a non-empty JSON array")
    if len(data) > MAX_ITEMS:
        fail(1, f"{a.file} has {len(data)} items; the limit is {MAX_ITEMS}")

    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    saved, saved_urls = [], []
    try:
        table = boto3.resource("dynamodb", region_name=a.region).Table(a.table)
        check_key_schema(table)
        to_save, dupes, invalid = plan(data, load_known_keys(table))
        if a.interactive and not a.dry_run:
            print(f"Table: {a.table}\nNew ({len(to_save)}):")
            print("".join(f"  + {i['name']}  ({i['blogger']})\n" for i in to_save) or "  none\n", end="")
            print(f"Duplicates skipped ({len(dupes)}): {', '.join(dupes) or 'none'}")
            print(f"Invalid ({len(invalid)}): {', '.join(invalid) or 'none'}")
            if not to_save or input(f"\nInsert {len(to_save)} recipes into {a.table}? [y/N] ").strip().lower() != "y":
                print("Nothing inserted.")
                return
        if not a.dry_run:
            for item in to_save:
                table.put_item(
                    Item=build_item(**item),
                    ConditionExpression="attribute_not_exists(recipe_id)",  # never overwrite
                )
                saved.append(item["name"])
                saved_urls.append(item["url"])
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code == "ResourceNotFoundException":
            fail(2, f"table '{a.table}' not found in this region")
        fail(3, f"AWS error ({code}) after saving {len(saved)} recipes; re-running is safe, duplicates are skipped")
    except BotoCoreError as e:
        fail(3, f"{type(e).__name__}: {e}")

    urls_added = append_urls(a.urls_file, saved_urls)
    print(json.dumps({
        "table": a.table,
        "dry_run": a.dry_run,
        "saved": len(saved),
        "urls_file_added": urls_added,
        "new_names": [i["name"] for i in to_save],
        "duplicate_names": dupes,
        "invalid": invalid,
    }, indent=2))


if __name__ == "__main__":
    main()
