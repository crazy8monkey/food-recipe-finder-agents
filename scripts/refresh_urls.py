#!/usr/bin/env python3
"""
Save every recipe URL in your DynamoDB table to data/recipes/existing_urls.txt (one per line).

    python3 scripts/refresh_urls.py
    python3 scripts/refresh_urls.py --table recipe_list_dev

Table and region come from .env (RECIPE_TABLE, DB_REGION_NAME); flags override.
Read-only: it only scans the table.
"""
import argparse
import os
import re
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("error: python-dotenv is not installed. Run: pip install -r requirements.txt")

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"  # repo root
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


def fail(code, msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def fetch_urls(table):
    urls = []
    kwargs = {"ProjectionExpression": "#u", "ExpressionAttributeNames": {"#u": "url"}}
    while True:
        resp = table.scan(**kwargs)
        urls += [i["url"].strip() for i in resp.get("Items", []) if isinstance(i.get("url"), str) and i["url"].strip()]
        if "LastEvaluatedKey" not in resp:
            return urls
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file")
    explicit = pre.parse_known_args(argv)[0].env_file
    loaded = load_env(explicit)  # real environment variables win over .env files
    ap = argparse.ArgumentParser(description="Write the table's recipe URLs to a file.")
    ap.add_argument("--table", default=os.getenv("RECIPE_TABLE"))
    ap.add_argument("--region", default=env_region())
    ap.add_argument("--env-file", help="path to a .env file (default: repo root, then current folder)")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "data" / "recipes" / "existing_urls.txt"))
    a = ap.parse_args(argv)

    if not a.table or a.table == "CHANGE-ME":
        missing("table", "RECIPE_TABLE", explicit, loaded)
    a.region = require_region(a.region, explicit, loaded)
    if not TABLE_RE.match(a.table):
        fail(1, "invalid table name")

    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        table = boto3.resource("dynamodb", region_name=a.region).Table(a.table)
        urls = fetch_urls(table)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        fail(2 if code == "ResourceNotFoundException" else 3, f"AWS error ({code}) on table '{a.table}'")
    except BotoCoreError as e:
        fail(3, f"{type(e).__name__}: {e}")

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    with open(a.out, "w") as f:
        f.write("".join(u + "\n" for u in urls))
    print(f"{len(urls)} URLs saved to {a.out} from {a.table}")


if __name__ == "__main__":
    main()
