#!/usr/bin/env python3
"""Quality checks (evals) for the agents, measured against my own later decisions, not made-up answers.

Everything the workflows saved is kept in data/history/ (and the latest files in data/). Each check
compares what was saved with what my data says now, after my own review and edits:

  rules     mapping rules saved by rules-apply: still as saved, changed by me (source "you"), changed
            by a later rule, or gone; plus, when the rule makers proposed a rule for a line I had
            already fixed myself, how often they agreed with me
  fill      hidden recipes filled by fill-apply that I later made visible: ingredients kept exactly,
            edited, and how much (from the snapshot's copy of my recipe table, as of the last sync)
  brands    brands saved by brands.py insert: still saved as is, edited by me, or deleted
            (from data/brands/existing_brands.json, as of the last sync)
  recipes   recipes saved by insert_recipes.py: still in my table or removed
            (from data/recipes/existing_urls.txt, as of the last sync)

Read-only: it reads local files only (run the syncs first for fresh numbers). Writes data/evals/report.md.
A falling "kept" share after a prompt or model change is the signal to look closer.

  python3 scripts/evals.py [rules|fill|brands|recipes|all] [--json]
"""
import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from insert_recipes import normalize_url  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"


def files(data, name, live):
    """The live file plus every copy of it in data/history/, each applied save counted once."""
    found = [data / live] + sorted((data / "history").glob(f"*/**/{name}"))
    out, seen = [], set()
    for p in found:
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        key = (d.get("applied_at") or d.get("saved_at"), json.dumps(d.get("rules") or d.get("ready") or d.get("rows")
                                                                   or d.get("saved"), sort_keys=True)[:2000])
        if key in seen:
            continue
        seen.add(key)
        out.append((p, d))
    return out


def share(n, total):
    return round(n / total, 3) if total else None


def check_rules(data):
    try:
        mapper = {e["key"]: e for e in json.loads((data / "ingredients" / "ingredient_mapper.json").read_text())}
    except (OSError, ValueError, KeyError, TypeError):
        mapper = {}
    latest, agree, disagree = {}, 0, 0
    for _, d in files(data, "rules_final.json", "ingredients/snapshot/rules_final.json"):
        for r in d.get("rules") or []:
            if r.get("status") == "applied":
                latest[r["key"]] = (d.get("applied_at") or "", r)
            elif str(r.get("status", "")).startswith("refused: now one of your own"):
                mine = mapper.get(r["key"], {})
                if sorted(mine.get("ids", [])) == sorted(r.get("ids", [])):
                    agree += 1
                else:
                    disagree += 1
    c, corrected = Counter(), []
    for key, (_, r) in latest.items():
        e = mapper.get(key)
        if not e:
            c["gone"] += 1
        elif sorted(e.get("ids", [])) == sorted(r.get("ids", [])):
            c["kept"] += 1
        elif e.get("source") == "you":
            c["corrected_by_me"] += 1
            corrected.append({"line": r.get("line"), "rule": r.get("ingredients"), "mine": e.get("items")})
        else:
            c["changed_by_a_later_run"] += 1
    judged = c["kept"] + c["corrected_by_me"]
    return {"rules_saved": len(latest), **c, "kept_share": share(c["kept"], judged),
            "agreed_with_my_fixes": agree, "disagreed_with_my_fixes": disagree,
            "agreement_share": share(agree, agree + disagree), "examples_corrected": corrected[:20]}


def check_fill(data):
    filled = {}
    for _, d in files(data, "fill_plan.json", "ingredients/snapshot/fill_plan.json"):
        for r in d.get("ready") or []:
            if r.get("status") in ("filled", "filled_not_verified"):
                filled[r["recipe_id"]] = r
    db = data / "ingredients" / "snapshot" / "snapshot.db"
    now, names = {}, {}
    if db.is_file() and filled:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        names = {i: n for i, n in con.execute("SELECT ingredient_id, name FROM ingredients")}
        q = ",".join("?" * len(filled))
        for rid, js in con.execute(f"SELECT recipe_id, db_json FROM recipes WHERE recipe_id IN ({q})", list(filled)):
            try:
                now[rid] = set(json.loads(js or "[]"))
            except ValueError:
                pass
    c, edits = Counter(), []
    for rid, r in filled.items():
        if rid not in now:
            c["still_hidden_or_not_synced"] += 1
            continue
        ours = {names.get(i, i) for i in r["ingredient_ids"]}
        if ours == now[rid]:
            c["kept_exactly"] += 1
        else:
            c["edited_by_me"] += 1
            edits.append({"recipe_id": rid, "removed": sorted(ours - now[rid]), "added": sorted(now[rid] - ours)})
    judged = c["kept_exactly"] + c["edited_by_me"]
    removed = sum(len(e["removed"]) for e in edits)
    added = sum(len(e["added"]) for e in edits)
    return {"recipes_filled": len(filled), **c, "kept_share": share(c["kept_exactly"], judged),
            "ingredients_i_removed": removed, "ingredients_i_added": added, "examples_edited": edits[:20]}


def check_brands(data):
    saved = {}
    for _, d in files(data, "insert_plan.json", "brands/insert_plan.json"):
        if d.get("undone_at"):
            continue
        for r in d.get("rows") or []:
            if r.get("status") == "saved" and r.get("key"):
                saved[r["key"]] = r["item"]
    try:
        now = {b["brand_id"]: b for b in json.loads((data / "brands" / "existing_brands.json").read_text())["brands"]
               if b.get("brand_id")}
    except (OSError, ValueError, KeyError, TypeError):
        now = None
    if now is None:
        return {"brands_saved": len(saved), "note": "run `python3 scripts/brands.py sync` first"}
    c, examples = Counter(), []
    for bid, it in saved.items():
        b = now.get(bid)
        if not b:
            c["deleted_by_me"] += 1
            examples.append({"name": it.get("name"), "what": "deleted"})
        elif (b.get("name") or "").strip() != it["name"].strip():
            c["renamed_by_me"] += 1
            examples.append({"name": it.get("name"), "what": f"renamed to {b.get('name')}"})
        elif b.get("selling_ingredients") is not None and not set(it["selling_ingredients"]) <= set(b["selling_ingredients"]):
            c["ingredients_removed_by_me_or_a_later_run"] += 1
        else:
            c["kept"] += 1
    return {"brands_saved": len(saved), **c, "kept_share": share(c["kept"], len(saved)), "examples": examples[:20]}


def check_recipes(data):
    saved = set()
    for _, d in files(data, "saved_recipes.json", "recipes/saved_recipes.json"):
        saved |= set(d.get("urls") or [])
    p = data / "recipes" / "existing_urls.txt"
    if not p.is_file():
        return {"recipes_saved": len(saved), "note": "run `python3 scripts/refresh_urls.py` first"}
    now = {normalize_url(u) for u in p.read_text().split() if u.strip()}
    gone = sorted(u for u in saved if normalize_url(u) not in now)
    return {"recipes_saved": len(saved), "still_in_my_table": len(saved) - len(gone), "removed_by_me": len(gone),
            "kept_share": share(len(saved) - len(gone), len(saved)), "examples_removed": gone[:20]}


CHECKS = {"rules": check_rules, "fill": check_fill, "brands": check_brands, "recipes": check_recipes}


def report(results):
    lines = ["# Agent quality checks", "",
             "Measured against my own later decisions (see scripts/evals.py). `kept_share` is the share of what the",
             "agents produced that I left as it was; lower means more of their work needed my corrections.", ""]
    for name, r in results.items():
        lines += [f"## {name}", ""]
        for k, v in r.items():
            if not isinstance(v, list):
                lines.append(f"- {k}: {v}")
        for k, v in r.items():
            if isinstance(v, list) and v:
                lines += ["", f"{k}:"] + [f"- {json.dumps(x, ensure_ascii=False)}" for x in v]
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("check", nargs="?", default="all", choices=["all", *CHECKS])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--data", default=str(DATA), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    data = Path(a.data)
    results = {n: f(data) for n, f in CHECKS.items() if a.check in ("all", n)}
    out = data / "evals" / "report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report(results))
    if a.json:
        print(json.dumps(results, indent=1, ensure_ascii=False))
    else:
        for n, r in results.items():
            summary = {k: v for k, v in r.items() if not isinstance(v, list)}
            print(f"{n}: {json.dumps(summary)}")
        print(f"report: {out}")


if __name__ == "__main__":
    main()
