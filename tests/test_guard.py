"""The PreToolUse guard (.claude/hooks/guard.py): what it denies, asks about, and lets through."""
import json
import subprocess
import sys

import pytest

from conftest import ROOT

GUARD = ROOT / ".claude" / "hooks" / "guard.py"


def run(tool, agent=None, **inp):
    data = {"tool_name": tool, "tool_input": inp, "cwd": str(ROOT)}
    if agent:
        data["agent_type"] = agent
    p = subprocess.run([sys.executable, str(GUARD)], input=json.dumps(data), capture_output=True, text=True, timeout=10)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] if p.stdout.strip() else None


@pytest.mark.parametrize("cmd", [
    "cat .env", "cat ./.env", "grep TABLE .env", "cp .env /tmp/x", "cat .env.local",
    "cat ~/.aws/credentials", "ls ~/.aws", "echo $AWS_SECRET_ACCESS_KEY", "printenv", "env",
    "aws dynamodb scan --table-name x", "python3 -c 'import boto3; t.put_item(Item={})'",
    "python3 scripts/insert_recipes.py --file data/recipes/recipes.json --table other",
    "python3 scripts/brands.py insert --yes && echo done",
    "python3 scripts/brands.py insert --yes; rm -rf data",
    "python3 scripts/snapshot.py stamp --yes | tee x",
])
def test_bash_denied(cmd):
    assert run("Bash", command=cmd) == "deny"


@pytest.mark.parametrize("cmd", [
    "python3 scripts/insert_recipes.py --file data/recipes/recipes.json",
    "python3 scripts/snapshot.py fill-apply --yes",
    "python3 scripts/snapshot.py fill-apply --yes --skip 3",
    "python3 scripts/brands.py insert --yes",
    "python3 scripts/brands.py insert --yes --skip 2",
    "python3 scripts/filler.py match --apply",
    "python3 scripts/brands.py undo --yes",
    "python3 scripts/snapshot.py fill-undo --yes",
    "scripts/brands.py insert --yes",
    "python3 -u scripts/brands.py insert --yes",
])
def test_database_writes_ask(cmd):
    assert run("Bash", command=cmd) == "ask"
    assert run("Bash", agent="brand-inserter", command=cmd) == "ask"


@pytest.mark.parametrize("cmd", [
    "ls", "git status", "python3 scripts/snapshot.py stamp --yes", "python3 scripts/brands.py insert --dry-run",
    "python3 scripts/insert_recipes.py --file data/recipes/recipes.json --dry-run",
    "python3 scripts/snapshot.py fill-plan", "python3 scripts/brands.py check --groups 3",
    "cat .env.example", "python3 -m pytest -q",
    "sed -n 40,95p scripts/insert_recipes.py", "grep -n yes scripts/brands.py | head",
    "git diff scripts/snapshot.py > /tmp/d", "python3 scripts/brands.py undo --dry-run",
])
def test_bash_passes(cmd):
    assert run("Bash", command=cmd) is None


@pytest.mark.parametrize("tool,key,path", [
    ("Read", "file_path", ".env"), ("Read", "file_path", str(ROOT / ".env")), ("Read", "file_path", "~/.aws/credentials"),
    ("Edit", "file_path", ".env"), ("Write", "file_path", ".env.production"), ("Grep", "path", ".env"),
    ("Glob", "pattern", "**/.env"),
])
def test_secret_files_denied(tool, key, path):
    assert run(tool, **{key: path}) == "deny"


@pytest.mark.parametrize("agent,path", [
    ("brand-scout", "data/brands/research/scout-3.json"),
    ("recipe-scout", str(ROOT / "data/recipes/research/scout-12.json")),
    ("recipe-reviewer", "data/recipes/recipes.json"),
    ("ingredient-reader", "data/ingredients/snapshot/reader-4.json"),
    ("ingredient-rule-maker", "data/ingredients/snapshot/rules_proposed-2.json"),
    ("some-other-agent", "data/brands/anything.json"),
    (None, "scripts/brands.py"),            # the main session may edit code
])
def test_allowed_writes(agent, path):
    assert run("Write", agent=agent, file_path=path, content="x") is None


@pytest.mark.parametrize("agent,path", [
    ("brand-scout", "data/brands/new_brands.json"),
    ("brand-scout", "data/brands/research/../new_brands.json"),
    ("brand-scout", "data/brands/research/scout-1.json.sh"),
    ("brand-scout", ".claude/settings.json"),
    ("recipe-scout", "data/recipes/recipes.json"),
    ("recipe-reviewer", "criteria.md"),
    ("ingredient-reader", "data/ingredients/ingredient_mapper.json"),
    ("ingredient-rule-maker", "data/ingredients/ingredient_mapper.json"),
    ("some-other-agent", "scripts/brands.py"),
    ("some-other-agent", "/tmp/elsewhere.json"),
])
def test_agent_writes_denied(agent, path):
    assert run("Write", agent=agent, file_path=path, content="x") == "deny"
    assert run("Edit", agent=agent, file_path=path, old_string="a", new_string="b") == "deny"


def test_bad_input_is_denied():
    p = subprocess.run([sys.executable, str(GUARD)], input="not json", capture_output=True, text=True, timeout=10)
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
