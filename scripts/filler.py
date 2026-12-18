#!/usr/bin/env python3
"""
Recipe ingredient filler: for recipes that are NOT visible and have EMPTY ingredients, match the ingredient
lines on the recipe's web page to YOUR ingredient table and save the matched ingredient_ids on the recipe.

    python3 scripts/filler.py pending --limit 10          # hidden recipes with empty ingredients -> data/ingredients/fill/fill_pending.json
    python3 scripts/filler.py pending --url https://...   # just that one recipe
    python3 scripts/filler.py match                        # preview data/ingredients/fill/fill_batch.json (writes nothing)
    python3 scripts/filler.py match --apply                # save the ingredient_ids on each recipe
    python3 scripts/filler.py fix 4 --to "Soy Sauce"       # correct line 4 of the last preview (edits data/ingredients/fill/fill_batch.json)
    python3 scripts/filler.py fix 7 --none

Input for `match` (data/ingredients/fill/fill_batch.json, written by the ingredient-reader agent in by-recipe mode), one entry per recipe:
    {"recipes": [{"url": "https://site.com/r/",
                  "ingredients": [{"line": "2 teaspoons soy sauce", "items": ["Soy Sauce"]},
                                  {"line": "2 tablespoons oil", "items": []}]}],
     "failed": ["urls whose page could not be read"]}
`items` are exact names from your ingredient table (data/ingredients/ingredient_names.json, written by `mapper.py names`).

How each line is decided (same engine as mapper.py): your saved fixes and lines already in data/ingredients/ingredient_mapper.json
win; otherwise the reader's picks (checked against the table); otherwise the script's word match. Every row is
numbered so you can fix it. New lines are added to data/ingredients/ingredient_mapper.json when you apply.

Safety: a recipe is only changed if it is hidden (visible is not true), not removed, and its `ingredients` is empty.
This is re-checked by the database itself at the moment of saving. visible is never changed. A recipe is only saved
if at least --min-coverage (default 0.5) of its lines mapped to an ingredient. After saving, each recipe is read back
and checked. Needs Scan on both tables and UpdateItem/GetItem on the recipe table. Settings come from .env:
RECIPE_TABLE, INGREDIENT_TABLE, DB_REGION_NAME. Exit codes: 0 ok, 1 bad input/settings, 2 table problem, 3 AWS error.
"""
import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mapper as mp  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"  # generated files (gitignored)
FILL_DIR = DATA_DIR / "ingredients" / "fill"       # this script's working files
PENDING_FILE = FILL_DIR / "fill_pending.json"
BATCH_FILE = FILL_DIR / "fill_batch.json"
REVIEW_FILE = FILL_DIR / "fill_review.json"
SKIPPED_FILE = FILL_DIR / "fill_skipped.txt"
FILL_DIR.mkdir(parents=True, exist_ok=True)
MAX_RECIPES = 25


def is_target(item):
    """Hidden (visible is not true), not removed, and no ingredients yet."""
    return not item.get("visible") and not item.get("remove") and not item.get("ingredients")


def clean_fill_batch(data):
    """-> ([(url, [(line, [names])])], failed_urls). Raises ValueError."""
    if not isinstance(data, dict) or not isinstance(data.get("recipes"), list):
        raise ValueError("expected an object with a `recipes` list")
    if not 1 <= len(data["recipes"]) <= MAX_RECIPES:
        raise ValueError(f"`recipes` must have 1 to {MAX_RECIPES} items")
    failed = data.get("failed", [])
    if not isinstance(failed, list) or not all(isinstance(u, str) and len(u) <= 2000 for u in failed):
        raise ValueError("`failed` must be a list of URLs")
    out = []
    for r in data["recipes"]:
        if not isinstance(r, dict) or set(r) - {"url", "ingredients"}:
            raise ValueError("every recipe must be an object with only `url` and `ingredients`")
        url = r.get("url")
        if not isinstance(url, str) or not mp.URL_RE.match(url.strip()) or len(url) > 2000:
            raise ValueError("`url` must be an http(s) link with no spaces")
        out.append((url.strip(), mp.clean_batch(r.get("ingredients"))))
    return out, failed


def plan_recipe(url, lines, by_url, index, saved, known_ids):
    """Decide one recipe. status: ok / not_found / ambiguous / not_hidden / removed / has_ingredients."""
    hits = by_url.get(mp.normalize_url(url), [])
    if not hits:
        return {"status": "not_found", "url": url, "note": "no recipe in the table has this URL"}
    if len(hits) > 1:
        return {"status": "ambiguous", "url": url,
                "note": "more than one recipe has this URL: " + ", ".join(h["recipe_id"] for h in hits)}
    r = hits[0]
    base = {"url": url, "recipe_id": r["recipe_id"], "recipe_name": r.get("name")}
    if r.get("remove"):
        return {**base, "status": "removed", "note": "recipe is removed, so it was left alone"}
    if r.get("visible"):
        return {**base, "status": "not_hidden", "note": "recipe is visible (live), so it was left alone"}
    if r.get("ingredients"):
        return {**base, "status": "has_ingredients", "note": f"recipe already has {len(r['ingredients'])} ingredients, so it was left alone"}
    groups, no_words = {}, []
    for line, names in lines:
        key = mp.line_key(line)
        if key:
            groups.setdefault(key, []).append((line, names))
        elif line not in no_words:
            no_words.append(line)
    decisions = [mp.decide(m, index, saved.get(k), known_ids) for k, m in groups.items()]
    ids = []
    for d in decisions:
        ids += [i for i in d["ids"] if i not in ids and i in known_ids]      # never an id that's gone from the table
    mapped = sum(any(i in known_ids for i in d["ids"]) for d in decisions)
    return {**base, "status": "ok", "decisions": decisions, "ingredient_ids": ids, "lines": len(decisions),
            "mapped_lines": mapped, "coverage": round(mapped / len(decisions), 2) if decisions else 0.0,
            "no_ingredient_words": no_words}


def save_recipe(recipes, res, known_ids, min_coverage):
    """Write the ingredient ids (conditionally) and read them back. Sets res['applied'/'verified'/'note']."""
    from botocore.exceptions import ClientError
    res.update(applied=False, verified=None, note=None)
    if not res["ingredient_ids"]:
        res["note"] = "nothing matched, so nothing was saved"
    elif res["coverage"] < min_coverage:
        res["note"] = (f"only {res['mapped_lines']} of {res['lines']} lines mapped (below {min_coverage:.0%}); "
                       "fix the lines or lower --min-coverage")
    else:
        try:
            recipes.update_item(
                Key={"recipe_id": res["recipe_id"]},
                UpdateExpression="SET #i = :ids",
                # the database re-checks, at this moment: hidden, not removed, ingredients still empty
                ConditionExpression=("attribute_exists(recipe_id) AND (attribute_not_exists(#v) OR #v = :no) "
                                     "AND (attribute_not_exists(#r) OR #r = :no) "
                                     "AND (attribute_not_exists(#i) OR #i = :empty)"),
                ExpressionAttributeNames={"#i": "ingredients", "#v": "visible", "#r": "remove"},
                ExpressionAttributeValues={":ids": res["ingredient_ids"], ":no": False, ":empty": []},
            )
            saved = recipes.get_item(Key={"recipe_id": res["recipe_id"]}).get("Item", {})
            res["applied"] = True
            res["verified"] = (saved.get("ingredients") == res["ingredient_ids"] and not saved.get("visible")
                               and all(i in known_ids for i in saved.get("ingredients", [])))
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            res["note"] = "recipe changed (now visible, removed, or has ingredients), so nothing was saved"
    return res


# ---------- commands ----------
def cmd_pending(a, explicit, loaded):
    if not 1 <= a.limit <= 200:
        mp.fail(1, "--limit must be between 1 and 200")
    db = mp.connect(a, explicit, loaded, recipes=True)
    items = mp.scan(db.Table(a.recipe_table), "recipe_id, #u, #n, ingredients, #v, #r",
                    {"#u": "url", "#n": "name", "#v": "visible", "#r": "remove"})
    usable = [i for i in items if isinstance(i.get("url"), str) and mp.URL_RE.match(i["url"].strip())]
    targets = [i for i in usable if is_target(i)]
    if a.url:
        if not mp.URL_RE.match(a.url):
            mp.fail(1, "--url must start with http:// or https:// and have no spaces")
        todo = [i for i in targets if mp.normalize_url(i["url"]) == mp.normalize_url(a.url)]
        if not todo:
            mp.fail(2, "no recipe with that URL is hidden with empty ingredients (it may be live, removed, already filled, or not in the table)")
    else:
        skipped = mp.read_lines(SKIPPED_FILE)
        todo = [i for i in targets if i["recipe_id"] not in skipped]
    todo = sorted(todo, key=lambda i: i["recipe_id"])
    batch = [{"recipe_id": i["recipe_id"], "name": i.get("name", ""), "url": i["url"].strip()} for i in todo[: a.limit]]
    Path(PENDING_FILE).write_text(json.dumps(batch, indent=2) + "\n")
    print(json.dumps({"recipes_total": len(items), "hidden_recipes": sum(1 for i in items if not i.get("visible") and not i.get("remove")),
                      "hidden_with_empty_ingredients": len(targets), "skipped_before": len(mp.read_lines(SKIPPED_FILE)),
                      "pending_total": len(todo), "written": len(batch), "groups": -(-len(batch) // mp.GROUP_SIZE),
                      "file": str(PENDING_FILE)}))


def cmd_match(a, explicit, loaded):
    path = Path(a.file or BATCH_FILE)
    try:
        entries, failed = clean_fill_batch(json.loads(path.read_text()))
    except (OSError, ValueError) as e:
        mp.fail(1, f"can't use {path}: {e}")
    if not 0 <= a.min_coverage <= 1:
        mp.fail(1, "--min-coverage must be between 0 and 1")
    db = mp.connect(a, explicit, loaded, recipes=True, ingredients=True)
    recipes = db.Table(a.recipe_table)
    items = mp.scan(recipes, "recipe_id, #u, #n, ingredients, #v, #r",
                    {"#u": "url", "#n": "name", "#v": "visible", "#r": "remove"})
    by_url = {}
    for i in items:
        k = mp.normalize_url(i.get("url"))
        if k:
            by_url.setdefault(k, []).append(i)
    rows = mp.table_rows(db, a.ingredient_table)
    index = mp.build_index(rows)
    if not index:
        mp.fail(2, f"no usable rows (ingredient_id + name) in '{a.ingredient_table}'")
    known_ids = {r["ingredient_id"] for r in rows if isinstance(r.get("ingredient_id"), str)}
    saved = mp.load_mapper()

    results = [plan_recipe(url, lines, by_url, index, saved, known_ids) for url, lines in entries]
    n, review_lines = 0, []
    for res in results:                                     # number every line across recipes, for `fix`
        if res["status"] != "ok":
            continue
        res["review"] = []
        for d in res["decisions"]:
            n += 1
            d["n"] = n
            res["review"].append(mp.review_row(n, d))
            review_lines.append({**d, "recipe_id": res["recipe_id"], "recipe_name": res["recipe_name"]})
    Path(REVIEW_FILE).write_text(json.dumps({"lines": review_lines}, indent=2, ensure_ascii=False) + "\n")

    skipped_added = 0
    if a.apply:
        for res in results:
            if res["status"] == "ok":
                save_recipe(recipes, res, known_ids, a.min_coverage)
        entries_map = dict(saved)                           # teach the shared lookup what was just approved
        for res in results:
            if res.get("applied"):
                for d in res["decisions"]:
                    if d["status"] == "new":
                        entries_map[d["key"]] = {**{k: d[k] for k in ("key", "line", "items", "ids", "source")},
                                                 "updated": date.today().isoformat()}
        if entries_map != saved:
            mp.save_mapper(entries_map)
        give_up = [r["recipe_id"] for r in results if r["status"] == "ok" and not r["ingredient_ids"]]
        give_up += [i["recipe_id"] for u in failed for i in by_url.get(mp.normalize_url(u), []) if is_target(i)]
        skipped_added = mp.append_lines(SKIPPED_FILE, give_up)
    print(json.dumps({
        "dry_run": not a.apply, "min_coverage": a.min_coverage,
        "applied_count": sum(1 for r in results if r.get("applied")),
        "verified_count": sum(1 for r in results if r.get("verified")),
        "skipped_added": skipped_added, "failed_pages": failed,
        "results": [{**{k: r.get(k) for k in ("recipe_id", "recipe_name", "url", "status", "note", "lines", "mapped_lines",
                                              "coverage", "ingredient_ids", "applied", "verified", "review", "no_ingredient_words")
                        if k in r or k in ("url", "status")}} for r in results],
    }, indent=2, ensure_ascii=False))


def cmd_fix(a, explicit, loaded):
    if bool(a.to) == bool(a.none):
        mp.fail(1, "use `fix N --to NAME` (repeat --to for several) or `fix N --none`")
    path = Path(a.file or BATCH_FILE)
    try:
        lines = json.loads(Path(REVIEW_FILE).read_text())["lines"]
    except (OSError, ValueError, KeyError):
        mp.fail(1, f"no review file at {REVIEW_FILE}; run `match` first")
    L = next((x for x in lines if x.get("n") == a.n), None)
    if not L:
        mp.fail(1, f"no line {a.n} in the last preview (it has {len(lines)} lines)")
    try:
        raw = json.loads(path.read_text())
        clean_fill_batch(raw)
    except (OSError, ValueError) as e:
        mp.fail(1, f"can't use {path}: {e}")
    names, ids = [], []
    if a.to:
        db = mp.connect(a, explicit, loaded, ingredients=True)
        rows = mp.table_rows(db, a.ingredient_table)
        found, unknown = mp.resolve_names([t.strip() for t in a.to], mp.build_index(rows))
        if unknown:
            close = mp.suggest(unknown[0], [r["name"] for r in rows if isinstance(r.get("name"), str)])
            mp.fail(2, f"not an ingredient name in the table: {', '.join(unknown)}"
                    + (f". Did you mean: {', '.join(close)}?" if close else ""))
        names, ids = [e["name"] for e in found], [e["id"] for e in found]
    changed = [e for r in raw["recipes"] for e in r["ingredients"] if mp.line_key(e["line"].strip()) == L["key"]]
    if not changed:
        mp.fail(1, f"line {a.n} is not in {path} any more; run `match` again")
    was = changed[0].get("items", [])
    for e in changed:                                       # every recipe's line that says the same thing
        e["items"] = names
    path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
    entries = mp.load_mapper()                              # your fix is remembered for every later run
    entries[L["key"]] = {"key": L["key"], "line": L["line"], "items": names, "ids": ids, "source": "you",
                         "updated": date.today().isoformat()}
    mp.save_mapper(entries)
    print(json.dumps({"fixed_line": L["line"], "now_means": names or "no ingredient", "was": was,
                      "lines_updated_in_batch": len(changed), "batch_file": str(path),
                      "saved_in": str(mp.MAPPER_FILE)}, ensure_ascii=False))


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", help="path to a .env file (default: project folder, then current folder)")
    common.add_argument("--region", default=mp.env_region())
    common.add_argument("--recipe-table", default=os.getenv("RECIPE_TABLE"))
    common.add_argument("--ingredient-table", default=os.getenv("INGREDIENT_TABLE"))
    ap = argparse.ArgumentParser(description="Fill empty ingredients on hidden recipes from their web pages.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pending", parents=[common], help="list hidden recipes with empty ingredients")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--url", help="just this one recipe")
    p.set_defaults(fn=cmd_pending)
    p = sub.add_parser("match", parents=[common], help="preview (or --apply) data/ingredients/fill/fill_batch.json")
    p.add_argument("--file", help="default: data/ingredients/fill/fill_batch.json")
    p.add_argument("--apply", action="store_true", help="save the ingredient_ids on the recipes")
    p.add_argument("--min-coverage", type=float, default=0.5, help="share of lines that must map to save a recipe (default 0.5)")
    p.set_defaults(fn=cmd_match)
    p = sub.add_parser("fix", parents=[common], help="correct one numbered line of the last preview")
    p.add_argument("n", type=int)
    p.add_argument("--file", help="the batch file to correct (default: data/ingredients/fill/fill_batch.json)")
    p.add_argument("--to", action="append", metavar="NAME")
    p.add_argument("--none", action="store_true")
    p.set_defaults(fn=cmd_fix)
    return ap


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file")
    explicit = pre.parse_known_args(argv)[0].env_file
    loaded = mp.load_env(explicit)
    a = build_parser().parse_args(argv)
    try:
        a.fn(a, explicit, loaded)
    except SystemExit:
        raise
    except Exception as e:
        from botocore.exceptions import BotoCoreError, ClientError
        if isinstance(e, ClientError):
            code = e.response["Error"]["Code"]
            mp.fail(2 if code == "ResourceNotFoundException" else 3,
                    "a table was not found in this region" if code == "ResourceNotFoundException"
                    else f"AWS error ({code}); re-running is safe")
        if isinstance(e, BotoCoreError):
            mp.fail(3, f"{type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
