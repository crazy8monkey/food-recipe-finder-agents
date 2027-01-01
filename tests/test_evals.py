"""scripts/evals.py: scores what the workflows saved against my own later edits (local files only)."""
import json
import sqlite3

import evals


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def test_rules(tmp_path):
    put(tmp_path / "ingredients/snapshot/rules_final.json", {"applied_at": "t1", "rules": [
        {"key": "a", "line": "1 a", "ingredients": ["A"], "ids": ["1"], "status": "applied"},
        {"key": "b", "line": "1 b", "ingredients": ["B"], "ids": ["2"], "status": "applied"},
        {"key": "c", "line": "1 c", "ingredients": ["C"], "ids": ["3"], "status": "applied"},
        {"key": "d", "line": "1 d", "ingredients": ["D"], "ids": ["4"], "status": "refused: now one of your own fixes"}]})
    put(tmp_path / "ingredients/ingredient_mapper.json", [
        {"key": "a", "ids": ["1"], "items": ["A"], "source": "rule"},
        {"key": "b", "ids": ["9"], "items": ["Z"], "source": "you"},
        {"key": "d", "ids": ["4"], "items": ["D"], "source": "you"}])
    r = evals.check_rules(tmp_path)
    assert (r["kept"], r["corrected_by_me"], r["gone"], r["kept_share"]) == (1, 1, 1, 0.5)
    assert r["agreed_with_my_fixes"] == 1 and r["examples_corrected"][0]["mine"] == ["Z"]


def test_fill(tmp_path):
    put(tmp_path / "ingredients/snapshot/fill_plan.json", {"applied_at": "t", "ready": [
        {"recipe_id": "r1", "ingredient_ids": ["1", "2"], "status": "filled"},
        {"recipe_id": "r2", "ingredient_ids": ["1"], "status": "filled"},
        {"recipe_id": "r3", "ingredient_ids": ["1"], "status": "filled"}]})
    con = sqlite3.connect(tmp_path / "ingredients/snapshot/snapshot.db")
    con.executescript("CREATE TABLE ingredients(ingredient_id, name); CREATE TABLE recipes(recipe_id, db_json);")
    con.executemany("INSERT INTO ingredients VALUES(?,?)", [("1", "Salt"), ("2", "Pepper")])
    con.executemany("INSERT INTO recipes VALUES(?,?)", [("r1", '["Salt","Pepper"]'), ("r2", '["Salt","Oil"]')])
    con.commit()
    r = evals.check_fill(tmp_path)
    assert (r["kept_exactly"], r["edited_by_me"], r["still_hidden_or_not_synced"]) == (1, 1, 1)
    assert r["ingredients_i_added"] == 1


def test_brands_and_recipes(tmp_path):
    put(tmp_path / "brands/insert_plan.json", {"applied_at": "t", "rows": [
        {"status": "saved", "key": "k1", "item": {"name": "A", "url": "https://a.com", "selling_ingredients": ["1"]}},
        {"status": "saved", "key": "k2", "item": {"name": "B", "url": "https://b.com", "selling_ingredients": ["1"]}}]})
    put(tmp_path / "brands/existing_brands.json", {"brands": [{"brand_id": "k1", "name": "A", "selling_ingredients": ["1", "2"]}]})
    r = evals.check_brands(tmp_path)
    assert (r["kept"], r["deleted_by_me"], r["kept_share"]) == (1, 1, 0.5)
    put(tmp_path / "recipes/saved_recipes.json", {"urls": ["https://x.com/a/", "https://www.y.com/b"]})
    put(tmp_path / "recipes/existing_urls.txt", "https://x.com/a\n")
    r = evals.check_recipes(tmp_path)
    assert (r["still_in_my_table"], r["removed_by_me"]) == (1, 1)


def test_history_copies_count_once(tmp_path):
    plan = {"applied_at": "t1", "rules": [{"key": "a", "ids": ["1"], "status": "applied", "line": "a", "ingredients": ["A"]}]}
    put(tmp_path / "ingredients/snapshot/rules_final.json", plan)
    put(tmp_path / "history/20270101T000000Z-ingredients-rules-apply/ingredients/snapshot/rules_final.json", plan)
    put(tmp_path / "ingredients/ingredient_mapper.json", [{"key": "a", "ids": ["1"], "items": ["A"], "source": "rule"}])
    assert evals.check_rules(tmp_path)["rules_saved"] == 1


def test_cli_writes_report(tmp_path, capsys):
    evals.main(["all", "--data", str(tmp_path)])
    assert (tmp_path / "evals/report.md").read_text().startswith("# Agent quality checks")
