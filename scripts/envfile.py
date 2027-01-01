"""Settings from .env, shared by every script (one copy instead of three).

Looks for .env in order: --env-file, the repo root, the current folder. The first file found wins per
variable, and real environment variables win over every file. Values are loaded into the process
environment only; nothing here prints them.
"""
import os
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("error: python-dotenv is not installed. Run: pip install -r requirements.txt")

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
REGION_VARS = ("DB_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION")


def env_candidates(explicit=None):
    paths = ([Path(explicit).expanduser()] if explicit else []) + [ENV_PATH, Path.cwd() / ".env"]
    out = []
    for p in paths:
        if p not in out:
            out.append(p)
    return out


def load_env(explicit=None):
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
    raise SystemExit(f"error: {what} is not set. Add {var}=... to your .env, or pass the flag.\n"
                     f"  looked for .env in: {looked}\n  loaded: {found}")


def need(value, what, var, explicit, loaded):
    return value or missing(what, var, explicit, loaded)


def require_region(region, explicit=None, loaded=()):
    return region or missing("region", "DB_REGION_NAME", explicit, loaded)
