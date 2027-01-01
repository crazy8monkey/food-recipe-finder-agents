"""Every agent and skill frontmatter parses (a YAML error silently drops an agent), and the settings are valid."""
import json
import re

import pytest
import yaml

from conftest import ROOT

AGENTS = sorted((ROOT / ".claude" / "agents").rglob("*.md"))
SKILLS = sorted((ROOT / ".claude" / "skills").glob("*/SKILL.md"))


def frontmatter(path):
    text = path.read_text()
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert m, f"{path} has no --- frontmatter block"
    data = yaml.safe_load(m.group(1))
    assert isinstance(data, dict)
    return data


@pytest.mark.parametrize("path", AGENTS, ids=lambda p: p.stem)
def test_agent_frontmatter(path):
    fm = frontmatter(path)
    assert fm.get("name") == path.stem
    assert isinstance(fm.get("description"), str) and fm["description"].strip()
    assert isinstance(fm.get("tools"), str) and fm["tools"].strip(), "every agent lists its tools"
    assert fm.get("model") in ("haiku", "sonnet", "opus", "inherit"), "every agent names its model"
    assert isinstance(fm.get("maxTurns"), int) and 1 <= fm["maxTurns"] <= 300, "every agent has a turn limit"
    if "Bash(" in fm["tools"] and "Web" not in fm["tools"]:
        assert fm["model"] == "haiku", "agents that only run a script use the cheapest model"


@pytest.mark.parametrize("path", SKILLS, ids=lambda p: p.parent.name)
def test_skill_frontmatter(path):
    fm = frontmatter(path)
    assert isinstance(fm.get("description"), str) and fm["description"].strip()


def test_found_them():
    assert len(AGENTS) >= 12 and len(SKILLS) >= 3


def test_no_agent_can_write_the_database_unguarded():
    """Only the inserter/filler agents may run the database-write commands (the guard also asks me each time)."""
    writers = {"recipe-inserter", "ingredient-filler", "brand-inserter", "ingredient-syncer"}
    for path in AGENTS:
        tools = frontmatter(path)["tools"]
        if re.search(r"insert_recipes\.py --file data/recipes/recipes\.json\)|fill-apply|insert --yes|stamp --yes", tools):
            assert path.stem in writers, path.stem


def test_settings():
    s = json.loads((ROOT / ".claude" / "settings.json").read_text())
    assert "Read(./.env)" in s["permissions"]["deny"]
    cmd = s["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "guard.py" in cmd
    for tool in ("Bash", "Read", "Write", "Edit"):
        assert tool in s["hooks"]["PreToolUse"][0]["matcher"].split("|")
