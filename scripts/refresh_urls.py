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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from envfile import env_region, load_env, missing, require_region  # noqa: E402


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
