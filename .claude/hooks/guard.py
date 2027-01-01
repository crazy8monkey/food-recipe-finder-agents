#!/usr/bin/env python3
"""PreToolUse guard for this project: enforces the rules in CLAUDE.md instead of only asking for them.

Reads the hook input (JSON) on stdin and, when a rule applies, prints a decision:
  deny  - never: reading .env or ~/.aws, AWS credentials or the aws CLI in a shell command,
          insert_recipes.py --table, a database-write command chained with other commands,
          inline boto3 writes, and any file write by a subagent outside the paths it owns.
  ask   - always asks me, even when an agent's tools allow it: the database writes
          (insert_recipes.py without --dry-run, snapshot.py fill-apply --yes, brands.py insert --yes,
          filler.py match --apply). snapshot.py stamp --yes is left alone (it runs automatically).
Anything else: no output, exit 0 (the normal permission rules decide).
"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent

# What each subagent may write (paths relative to the repo). The web-reading agents get only their own files;
# any other subagent may write only under data/. Subagents never write code, settings, hooks or docs.
AGENT_WRITES = {
    "brand-scout": [r"data/brands/research/scout-\d+\.json"],
    "recipe-scout": [r"data/recipes/research/scout-\d+\.json"],
    "recipe-reviewer": [r"data/recipes/recipes\.json"],
    "ingredient-reader": [r"data/ingredients/snapshot/reader-\d+\.json",
                          r"data/ingredients/map/ingredients_batch\.json",
                          r"data/ingredients/fill/fill_batch\.json"],
    "ingredient-rule-maker": [r"data/ingredients/snapshot/rules_proposed-\d+\.json"],
}
ANY_AGENT_WRITES = [r"data/.+"]

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Grep", "Glob", "NotebookRead"}

DB_WRITE_SCRIPTS = re.compile(r"\b(insert_recipes|snapshot|brands|filler)\.py\b")
SHELL_CHAIN = re.compile(r"[;&|`\n]|\$\(|>|<")
AWS_SECRET = re.compile(r"""AWS_(SECRET_ACCESS_KEY|ACCESS_KEY_ID|SESSION_TOKEN)|aws_secret|(^|[\s/'"=~])\.aws(/|\s|$)""")
AWS_CLI = re.compile(r"(^|[\s;&|(`])aws(\s|$)")
ENV_IN_CMD = re.compile(r"(^|[\s/'\"=<:])\.env(?!\.example)(\.[\w.-]+)?(?=$|[\s'\";|&)>])")
ENV_DUMP = re.compile(r"(^|[\s;&|(`])(printenv|env|set|export\s+-p|declare\s+-x)(\s*$|\s*[;&|)])")
INLINE_BOTO_WRITE = re.compile(r"boto3", re.I)
BOTO_WRITE_CALL = re.compile(r"put_item|update_item|delete_item|batch_write|delete_table|transact_write|create_table")


# (script, subcommand, flag that makes it write, what it writes): each always asks me first
DB_WRITES = [
    ("snapshot", "fill-apply", "--yes", "sets ingredients on hidden recipes"),
    ("snapshot", "fill-undo", "--yes", "takes back ingredients that fill-apply set"),
    ("brands", "insert", "--yes", "saves brands to BRAND_TABLE"),
    ("brands", "undo", "--yes", "reverses an applied brand preview in BRAND_TABLE"),
    ("filler", "match", "--apply", "writes ingredients to RECIPE_TABLE"),
]


def runs(c, script):
    """True if the command runs scripts/<script>.py (with python, or as a program), not just mentions it."""
    return bool(re.search(rf"python[\w.]*\s[^;&|]*\b{script}\.py\b", c)
                or re.search(rf"(^|[;&|(`]\s*|\b(exec|env|sudo|nohup|time|xargs)\s+)(\S*/)?{script}\.py\b", c))


def decide(decision, reason):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "permissionDecision": decision,
                                             "permissionDecisionReason": reason}}))
    sys.exit(0)


def is_secret_path(p):
    """.env (and .env.local, .env.prod, ...; not .env.example) and anything in ~/.aws."""
    if not p:
        return False
    s = str(p)
    path = Path(os.path.expanduser(s))
    name = path.name
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return True
    parts = path.parts
    return ".aws" in parts or s.startswith("~/.aws")


def repo_relative(p, cwd):
    """The path relative to the repo, or None if it is outside it (after resolving .. and links)."""
    path = Path(os.path.expanduser(str(p)))
    if not path.is_absolute():
        path = Path(cwd or ROOT) / path
    try:
        return path.resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return None


def check_bash(cmd):
    c = " ".join(cmd.split())
    if ENV_IN_CMD.search(cmd) or AWS_SECRET.search(cmd) or ENV_DUMP.search(cmd):
        decide("deny", "CLAUDE.md: never read, print or write AWS credentials, .env, or ~/.aws.")
    if AWS_CLI.search(cmd):
        decide("deny", "The aws CLI is not used in this project; the scripts in scripts/ are the only database access.")
    if INLINE_BOTO_WRITE.search(cmd) and BOTO_WRITE_CALL.search(cmd):
        decide("deny", "Database writes go only through the approved script commands, never inline boto3 code.")
    if not DB_WRITE_SCRIPTS.search(cmd):
        return
    write = None
    if runs(c, "insert_recipes"):
        if re.search(r"--table\b", c):
            decide("deny", "CLAUDE.md: insert_recipes.py runs with --file and never --table.")
        if not re.search(r"--dry-run\b", c):
            write = "insert_recipes.py (inserts recipes into RECIPE_TABLE)"
    for script, sub, flag, what in DB_WRITES:
        if runs(c, script) and re.search(rf"\b{script}\.py\s+(.*\s)?{sub}\b", c) and re.search(rf"{flag}\b", c):
            write = f"{script}.py {sub} {flag} ({what})"
    stamp = runs(c, "snapshot") and re.search(r"\bsnapshot\.py\s+(.*\s)?stamp\b", c) and re.search(r"--yes\b", c)
    if (write or stamp) and SHELL_CHAIN.search(cmd):
        decide("deny", "A database-write command must run on its own: no ;, &&, |, redirects or substitutions.")
    if write:
        decide("ask", f"Database write: {write}. Approve only if you approved this preview in this run.")


def check_file(tool, inp, agent, cwd):
    paths = [inp.get(k) for k in ("file_path", "notebook_path", "path") if inp.get(k)]
    if tool == "Glob" and inp.get("pattern"):
        paths.append(inp["pattern"])
    if tool == "Grep" and inp.get("glob"):
        paths.append(inp["glob"])
    if any(is_secret_path(p) for p in paths):
        decide("deny", "CLAUDE.md: never read, print or write AWS credentials, .env, or ~/.aws.")
    if tool not in WRITE_TOOLS or not agent:
        return
    allowed = AGENT_WRITES.get(agent, ANY_AGENT_WRITES)
    for p in paths:
        r = repo_relative(p, cwd)
        if r is None or not any(re.fullmatch(pat, r) for pat in allowed):
            decide("deny", f"{agent} may write only {', '.join(allowed)} (not {r or p}).")


def main():
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        decide("deny", "guard.py could not read the hook input.")
    tool = data.get("tool_name") or ""
    inp = data.get("tool_input") or {}
    agent = data.get("agent_type") or None   # set when a subagent makes the call
    cwd = data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR")
    if tool == "Bash":
        check_bash(str(inp.get("command") or ""))
    elif tool in WRITE_TOOLS or tool in READ_TOOLS:
        check_file(tool, inp, agent, cwd)


if __name__ == "__main__":
    main()
