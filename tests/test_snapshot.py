"""scripts/snapshot.py database writes: fill-apply (only an approved, unchanged plan; only hidden recipes that
still have no ingredients) and stamp (only adds a missing updated_at, never overwrites or creates)."""
import json

import pytest

import snapshot as s
from conftest import REGION, make_table

T = ["--region", REGION, "--recipe-table", "recipes"]


@pytest.fixture
def snap(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "SNAP_DIR", tmp_path)
    monkeypatch.setattr(s, "DB_FILE", tmp_path / "snapshot.db")
    monkeypatch.setattr(s, "FILL_PLAN_FILE", tmp_path / "fill_plan.json")
    monkeypatch.setattr(s, "rel", str)
    con = s.open_db()
    con.executemany("INSERT INTO ingredients VALUES(?, ?)", [("i1", "Salt"), ("i2", "Pepper")])
    con.commit()
    return con


@pytest.fixture
def recipes(aws, snap):
    t = make_table(aws, "recipes", key="recipe_id")
    t.put_item(Item={"recipe_id": "r1", "name": "A", "visible": False})
    t.put_item(Item={"recipe_id": "r2", "name": "B", "visible": False, "ingredients": []})
    t.put_item(Item={"recipe_id": "r3", "name": "C", "visible": True})                   # became visible meanwhile
    t.put_item(Item={"recipe_id": "r4", "name": "D", "visible": False, "ingredients": ["i2"]})  # filled meanwhile
    t.put_item(Item={"recipe_id": "r5", "name": "E", "visible": False, "remove": True})
    return t


def plan(rows):
    ready = [{"n": n, "recipe_id": rid, "ingredient_ids": ids, "status": "ready"} for n, (rid, ids) in enumerate(rows, 1)]
    p = {"applied_at": None, "plan_hash": s.fill_plan_hash(ready), "ready": ready}
    s.FILL_PLAN_FILE.write_text(json.dumps(p))
    return p


def run(capsys, *args):
    s.main(list(args) + T)
    return json.loads(capsys.readouterr().out)


def refused(capsys, *args):
    with pytest.raises(SystemExit) as e:
        s.main(list(args) + T)
    assert e.value.code != 0
    return capsys.readouterr().err


def item(t, rid):
    return t.get_item(Key={"recipe_id": rid})["Item"]


def test_fill_apply_needs_yes_and_a_plan(recipes, capsys):
    assert "--yes" in refused(capsys, "fill-apply")
    assert "fill-plan" in refused(capsys, "fill-apply", "--yes")


def test_fill_apply_writes_only_safe_recipes(recipes, capsys):
    plan([("r1", ["i1"]), ("r2", ["i1", "i2"]), ("r3", ["i1"]), ("r4", ["i1"]), ("r5", ["i1"]), ("r404", ["i1"])])
    out = run(capsys, "fill-apply", "--yes")
    assert out["filled"] == 2 and out["changed_meanwhile"] == 4
    assert item(recipes, "r1")["ingredients"] == ["i1"] and "updated_at" in item(recipes, "r1")
    assert item(recipes, "r2")["ingredients"] == ["i1", "i2"]
    assert "ingredients" not in item(recipes, "r3")
    assert item(recipes, "r4")["ingredients"] == ["i2"]
    assert "ingredients" not in item(recipes, "r5")
    assert "Item" not in recipes.get_item(Key={"recipe_id": "r404"})          # never creates an item
    assert json.loads(s.FILL_PLAN_FILE.read_text())["applied_at"]


def test_fill_apply_runs_once(recipes, capsys):
    plan([("r1", ["i1"])])
    run(capsys, "fill-apply", "--yes")
    assert "already applied" in refused(capsys, "fill-apply", "--yes")


def test_fill_apply_refuses_an_edited_plan(recipes, capsys):
    p = plan([("r1", ["i1"])])
    p["ready"][0]["recipe_id"] = "r3"
    s.FILL_PLAN_FILE.write_text(json.dumps(p))
    assert "was changed" in refused(capsys, "fill-apply", "--yes")
    assert "ingredients" not in item(recipes, "r3")


def test_fill_apply_skip_and_unknown_ingredients(recipes, capsys):
    plan([("r1", ["i1"]), ("r2", ["i999"])])
    assert "no recipe numbered 7" in refused(capsys, "fill-apply", "--yes", "--skip", "7")
    out = run(capsys, "fill-apply", "--yes", "--skip", "1")
    assert out["skipped"] == 1 and out["refused"] == 1 and out["filled"] == 0
    assert "ingredients" not in item(recipes, "r1")


def test_fill_apply_refuses_a_table_with_another_key(aws, snap, capsys):
    make_table(aws, "recipes", key="id")
    plan([("r1", ["i1"])])
    assert "expected ['recipe_id']" in refused(capsys, "fill-apply", "--yes")


def test_stamp_only_adds_a_missing_updated_at(aws, snap, capsys):
    t = make_table(aws, "recipes", key="recipe_id")
    t.put_item(Item={"recipe_id": "r1", "name": "A"})
    t.put_item(Item={"recipe_id": "r2", "name": "B", "updated_at": "2025-01-01T00:00:00Z"})   # has one already
    s.set_meta(snap, "run", 1)
    snap.executemany("INSERT INTO recipes(recipe_id, updated_at) VALUES(?, NULL)", [("r1",), ("r2",), ("gone",)])
    snap.commit()
    assert run(capsys, "stamp", "--dry-run")["stamped"] == 0 and "updated_at" not in item(t, "r1")
    out = run(capsys, "stamp", "--yes")
    assert out["stamped"] == 1 and out["already_had_one"] == 1 and out["gone"] == 1
    assert item(t, "r1")["updated_at"].endswith("Z") and item(t, "r1")["name"] == "A"
    assert item(t, "r2")["updated_at"] == "2025-01-01T00:00:00Z"
    assert "Item" not in t.get_item(Key={"recipe_id": "gone"})


def test_fill_undo_takes_back_only_unchanged_recipes(recipes, capsys):
    plan([("r1", ["i1"]), ("r2", ["i1", "i2"])])
    run(capsys, "fill-apply", "--yes")
    recipes.update_item(Key={"recipe_id": "r2"}, UpdateExpression="SET ingredients = :i",
                        ExpressionAttributeValues={":i": ["i2"]})            # I fixed it by hand
    assert "--dry-run` first" in refused(capsys, "fill-undo", "--yes")
    assert run(capsys, "fill-undo", "--dry-run")["recipes"] == 2
    out = run(capsys, "fill-undo", "--yes")
    assert out["undone"] == 1 and out["changed_since"] == 1
    assert "ingredients" not in item(recipes, "r1")
    assert item(recipes, "r2")["ingredients"] == ["i2"]
    assert "already undone" in refused(capsys, "fill-undo", "--dry-run")
