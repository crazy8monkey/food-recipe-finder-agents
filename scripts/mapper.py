#!/usr/bin/env python3
"""
Ingredient mapper: builds a lookup of ingredient LINES (as printed on recipe web pages) -> ingredients from
YOUR ingredient table. It only reads from DynamoDB. It never changes a recipe.

    python3 scripts/mapper.py sync                       # bring data/ingredients/ingredient_mapper.json up to date with my current data (creates it if missing)
    python3 scripts/mapper.py names                      # your ingredient names -> data/ingredients/ingredient_names.json (for the reader);
                                                         # if the table changed since last time, live recipes become "not read" again
    python3 scripts/mapper.py pending --limit 20         # LIVE recipes not read yet -> data/ingredients/map/pending.json
    python3 scripts/mapper.py pending --url https://...  # just that one live recipe
    python3 scripts/mapper.py merge                      # preview data/ingredients/map/ingredients_batch.json (writes nothing)
    python3 scripts/mapper.py merge --group 1            # same, also compared with group 1's known ingredients
    python3 scripts/mapper.py merge --apply --group 1    # add it to data/ingredients/ingredient_mapper.json, mark group 1 of data/ingredients/map/pending.json done

    python3 scripts/mapper.py fix 4 --to "Soy Sauce"     # correct line 4 of the last preview: edits data/ingredients/map/ingredients_batch.json
    python3 scripts/mapper.py fix 3 --to "Shaoxing Wine" --to "Dry Sherry"
    python3 scripts/mapper.py fix 7 --none               # this line has no ingredient in my table
    python3 scripts/mapper.py forget "soy sauce"         # delete a saved line

Input for `merge` (data/ingredients/map/ingredients_batch.json, written by the ingredient-reader agent): a flat list.
    [ { "line": "2 teaspoons soy sauce", "items": ["Soy Sauce"] },
      { "line": "2 tablespoons oil", "items": [] } ]
`items` are the reader's picks: exact ingredient names from your table (data/ingredients/ingredient_names.json). The script checks
every pick against the table (an unknown name is dropped and shown) and against its own word matching.

Output: data/ingredients/ingredient_mapper.json, a list of { "line", "items", "ids", "source", "key", "updated" }.
  key     = what the line says without quantities ("2 teaspoons soy sauce" and "1 tbsp soy sauce" share one entry)
  source  = reader (the agent's pick), script (the script's word match, used when the reader picked nothing),
            known (an ingredient already on a visible recipe, saved as its own name -> itself),
            you (your fix; always wins)
Saved entries are never overwritten by a later batch; change one with `fix`.

Fixing: `fix N` rewrites the `items` of line N (and every line in the batch that says the same thing) in
data/ingredients/map/ingredients_batch.json, so the batch file is always the corrected end result. The fix is remembered in data/ingredients/map/fixed.json,
so the preview shows it as `you` (only while the batch still holds that same answer), and `merge --apply` saves it to data/ingredients/ingredient_mapper.json with source "you". If the
line is already saved in data/ingredients/ingredient_mapper.json, that entry is corrected too.

Sync: `sync` makes data/ingredients/ingredient_mapper.json match the data as it is now. Saved lines get their ingredient names
refreshed by id (renames); a line whose ingredient was deleted is forgotten (a "you" fix keeps the ingredients
that remain); every "known" entry is rebuilt from the ingredients on the visible recipes right now. Everything
else (reader/script entries, your fixes) is kept. Missing file = created. Run it every time before using the mapper.

Visible recipes' existing ingredients: `pending` also writes data/ingredients/map/known_ingredients.json, one entry per recipe in
data/ingredients/map/pending.json (same order) with the ingredients already associated with that visible recipe in the database
(`ingredients` = names, `ids` = ingredient_ids). The reader uses them as hints. `merge --group N` (preview or
--apply) compares the batch with group N's entries: a line that maps to an ingredient none of those recipes has
gets a CHECK note, and the output lists their known ingredients that no line matched. With --apply, those known
ingredients are also migrated into data/ingredients/ingredient_mapper.json (source "known": the ingredient's own name maps to
itself, so later lines that say the same thing, minus quantities, map to it). It never overwrites an entry. The
file is only used if it matches data/ingredients/map/pending.json (same recipes, same order); run `pending` again if it doesn't.

Only LIVE recipes (visible is true, remove not set) are ever listed for reading. Settings come from .env:
RECIPE_TABLE, INGREDIENT_TABLE, DB_REGION_NAME. Exit codes: 0 ok, 1 bad input/settings, 2 table problem, 3 AWS error.
"""
import argparse
import difflib
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

try:
    from dotenv import load_dotenv
except ImportError:
    sys.exit("error: python-dotenv is not installed. Run: pip install -r requirements.txt")

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"  # generated files (gitignored)
ENV_PATH = ROOT / ".env"
INGREDIENTS_DIR = DATA_DIR / "ingredients"          # shared by every ingredient job
MAP_DIR = INGREDIENTS_DIR / "map"                    # this script's working files
NAMES_FILE = INGREDIENTS_DIR / "ingredient_names.json"
MAPPER_FILE = INGREDIENTS_DIR / "ingredient_mapper.json"
PENDING_FILE = MAP_DIR / "pending.json"
PROCESSED_FILE = MAP_DIR / "processed.txt"
BATCH_FILE = MAP_DIR / "ingredients_batch.json"
REVIEW_FILE = MAP_DIR / "review.json"
FIXED_FILE = MAP_DIR / "fixed.json"
KNOWN_FILE = MAP_DIR / "known_ingredients.json"
MAP_DIR.mkdir(parents=True, exist_ok=True)

REGION_VARS = ("DB_REGION_NAME", "AWS_REGION", "AWS_DEFAULT_REGION")
TABLE_RE = re.compile(r"^[A-Za-z0-9_.-]{3,255}$")
URL_RE = re.compile(r"^https?://[^/\s]+\S*$")
GROUP_SIZE, MAX_BATCH_LINES = 10, 3000
_TRACKING = {"fbclid", "gclid", "mc_cid", "mc_eid", "ref"}


def fail(code, message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)


# ---------- settings (.env) ----------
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
            load_dotenv(p, override=False)  # real environment variables win over .env
            loaded.append(p)
    return loaded


def env_region():
    return next((os.environ[k] for k in REGION_VARS if os.environ.get(k)), None)


def need(value, what, var, explicit, loaded):
    if value:
        return value
    looked = ", ".join(str(p) for p in env_candidates(explicit))
    found = ", ".join(str(p) for p in loaded) or "none found"
    raise SystemExit(f"error: {what} is not set. Add {var}=... to your .env, or pass the flag.\n"
                     f"  looked for .env in: {looked}\n  loaded: {found}")


# ---------- text ----------
def normalize_url(url):
    """Comparison key only: host/path?real-params, lowercased, no www / scheme / tracking."""
    if not url or not isinstance(url, str):
        return ""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return url.strip().lower().rstrip("/")
    host = host[4:] if host.startswith("www.") else host
    kept = sorted((k, v) for k, v in parse_qsl(parsed.query)
                  if k.lower() not in _TRACKING and not k.lower().startswith("utm_"))
    return f"{host}{parsed.path.rstrip('/').lower()}{'?' + urlencode(kept) if kept else ''}"


def stem(word):
    """Crude singular form, applied to both sides so berry/berries and chili/chilies compare equal."""
    if len(word) > 3 and word.endswith("ies"):
        word = word[:-3] + "i"
    elif word.endswith(("ches", "shes", "xes", "sses", "oes")):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return word[:-1] + "i" if len(word) > 2 and word.endswith("y") else word


def tokens(text):
    """Stemmed words of a line. (Parentheticals dropped; prep notes after a comma dropped, unless the part before
    the comma has no ingredient word, as in '12 ounces fresh, thick wonton noodles'.)"""
    text = re.sub(r"\([^)]*\)", " ", text.lower())
    out = []
    for part in text.split(","):
        out += [stem(w) for w in re.findall(r"[a-z]+", part)]
        if any(t not in STOP and len(t) > 1 for t in out):
            break
    return out


# Words that are not ingredients (units, sizes, prep, filler): they never count as "left over" and are not part of a key.
STOP = {stem(w) for w in """
cup tablespoon tbsp tsp teaspoon oz ounce lb pound g gram kg kilo ml l liter litre pinch dash clove can piece
slice bunch handful sprig stalk head inch large medium small fresh freshly chopped minced sliced diced ground
whole optional taste serving garnish about of and or the a an to for into cut finely roughly thinly good
quality half bottom only more less plus some few extra your own preferred type kind such as like if needed use
fine coarse hot cold warm cooked uncooked raw dried frozen canned boneless skinless thick thin big little ripe
firm soft free low sodium unsalted salted packed heaping level divided room temperature crushed grated
smashed peeled trimmed rinsed drained thawed torn julienned
""".split()}


def line_key(line):
    """What a line says without quantities, sizes or prep: '2 teaspoons soy sauce' -> 'soi sauce' (stemmed words).
    Section headings such as 'For the sauce:' have no key."""
    if line.rstrip().endswith(":"):
        return ""
    return " ".join(t for t in tokens(line) if t not in STOP and len(t) > 1)


# ---------- your ingredient table ----------
def build_index(rows):
    """Table names as token sequences, longest first. `alts`: other rows sharing the same name
    (as text for CHECK notes; `alt_rows` keeps them as entries so they can be picked by exact name)."""
    index, seen = [], {}
    for r in sorted((r for r in rows if isinstance(r.get("ingredient_id"), str) and isinstance(r.get("name"), str)),
                    key=lambda r: (r["name"].lower(), r["ingredient_id"])):
        t = tuple(tokens(r["name"]))
        if not t:
            continue
        entry = {"toks": t, "id": r["ingredient_id"], "name": r["name"], "alts": []}
        if t in seen:
            seen[t]["alts"].append(f"{r['name']} ({r['ingredient_id']})")
            seen[t]["alt_rows"].append(entry)
            continue
        entry["alt_rows"] = []
        seen[t] = entry
        index.append(seen[t])
    index.sort(key=lambda e: (-len(e["toks"]), e["name"].lower()))
    return index


def all_rows(index):
    """Every table row in the index, including rows that share a base name with another."""
    return [x for e in index for x in [e] + e.get("alt_rows", [])]


def resolve_names(names, index):
    """Exact table names (any case, plurals ok) -> (entries found, names that are not in the table).
    A full name such as 'Milk (Evaporated)' picks that exact row before falling back to the word match,
    which ignores parentheses."""
    by_name = {e["toks"]: e for e in index}
    by_full = {}
    for e in all_rows(index):
        by_full.setdefault(" ".join(e["name"].lower().split()), e)
    found, unknown = [], []
    for name in names:
        e = by_full.get(" ".join(name.lower().split())) or by_name.get(tuple(tokens(name)))
        if e is None:
            unknown.append(name)
        elif e not in found:
            found.append(e)
    return found, unknown


def word_match(line, index):
    """The script's own matching: table names as whole words in the line, longest first, non-overlapping."""
    lt = tokens(line)
    used, found = [False] * len(lt), []
    for e in index:
        n = len(e["toks"])
        for i in range(len(lt) - n + 1):
            if tuple(lt[i:i + n]) == e["toks"] and not any(used[i:i + n]):
                used[i:i + n] = [True] * n
                found.append((i, e))
                break
    left = [t for t, u in zip(lt, used) if not u and t not in STOP and len(t) > 1]
    return [e for _, e in sorted(found, key=lambda x: x[0])], left


def suggest(line, names, n=3):
    """'Did you mean' names from the table for a line nothing matched."""
    words = [t for t in tokens(line) if t not in STOP and len(t) > 1]
    keyed = {" ".join(tokens(nm)): nm for nm in names}
    out = []
    for q in ([" ".join(words)] if words else []) + words:
        for k in difflib.get_close_matches(q, list(keyed), n=n, cutoff=0.72):
            if keyed[k] not in out:
                out.append(keyed[k])
    return out[:n]


# ---------- the mapper file ----------
def load_mapper(path=None):
    """data/ingredients/ingredient_mapper.json -> {key: entry}. Missing file = empty."""
    p = Path(path or MAPPER_FILE)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text())
        if not isinstance(data, list):
            raise ValueError("expected a list of entries")
        out = {}
        for e in data:
            if not (isinstance(e, dict) and isinstance(e.get("key"), str) and isinstance(e.get("line"), str)
                    and isinstance(e.get("items"), list) and isinstance(e.get("ids", []), list)):
                raise ValueError("every entry needs key, line, items, ids")
            out[e["key"]] = e
        return out
    except (OSError, ValueError) as e:
        fail(1, f"can't use {p}: {e}")


def save_mapper(entries, path=None):
    out = [{"line": e["line"], "items": e["items"], "ids": e.get("ids", []), "source": e.get("source", "reader"),
            "key": e["key"], "updated": e.get("updated", date.today().isoformat())}
           for _, e in sorted(entries.items())]
    Path(path or MAPPER_FILE).write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n")


def load_fixed():
    """data/ingredients/map/fixed.json: {key: [ingredient_ids]} for fixes made on the current batch."""
    p = Path(FIXED_FILE)
    try:
        data = json.loads(p.read_text()) if p.is_file() else {}
    except ValueError:
        data = {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, list)} if isinstance(data, dict) else {}


def save_fixed(fixed):
    Path(FIXED_FILE).write_text(json.dumps(dict(sorted(fixed.items())), indent=1, ensure_ascii=False) + "\n")


# ---------- the batch ----------
def clean_batch(data):
    """Validate the flat list. Returns [(line, [names])]. Raises ValueError."""
    if not isinstance(data, list) or not data:
        raise ValueError("expected a non-empty JSON list of {\"line\", \"items\"}")
    if len(data) > MAX_BATCH_LINES:
        raise ValueError(f"at most {MAX_BATCH_LINES} lines per batch")
    out = []
    for e in data:
        if not isinstance(e, dict) or set(e) - {"line", "items"}:
            raise ValueError("every entry must be an object with only `line` and `items`")
        line, items = e.get("line"), e.get("items", [])
        if not isinstance(line, str) or not line.strip() or len(line) > 300 or "\n" in line:
            raise ValueError("every `line` must be a non-empty single-line string of at most 300 characters")
        if (not isinstance(items, list) or len(items) > 6
                or not all(isinstance(x, str) and 0 < len(x.strip()) <= 100 and "\n" not in x for x in items)):
            raise ValueError("`items` must be a list of up to 6 short single-line ingredient names")
        out.append((line.strip(), [x.strip() for x in items]))
    return out


def decide(members, index, saved, known_ids, fixed_ids=None, hint_ids=None):
    """Final answer for one key. members: [(line, reader names)]. Returns an entry dict + review info."""
    line = members[0][0]
    # what the reader said, validated against the table
    answers, unknown = [], []
    for _, names in members:
        found, unk = resolve_names(names, index)
        answers.append(tuple(e["id"] for e in found))
        unknown += [u for u in unk if u not in unknown]
    ranked = sorted(set(answers), key=lambda a: (not a, -answers.count(a), answers.index(a)))  # a real answer beats an empty one
    reader = ranked[0] if ranked else ()
    by_id = {e["id"]: e for e in all_rows(index)}
    script_hits, leftover = word_match(line, index)
    script = tuple(e["id"] for e in script_hits)
    check = []
    if len(ranked) > 1:
        check.append("the reader gave different answers for this line")
    if unknown:
        check.append("reader named something not in the table: " + ", ".join(unknown))

    if saved:
        ids, source, status = saved.get("ids", []), saved.get("source", "reader"), "saved"
        names = saved.get("items", [])
        gone = [i for i in ids if i not in known_ids]
        if gone:
            check.append("a saved ingredient is no longer in the table")
        if reader and tuple(ids) != reader:
            check.append("the reader now says: " + ", ".join(by_id[i]["name"] for i in reader))
    elif fixed_ids is not None and tuple(fixed_ids) == reader:  # you corrected this line in the batch (even to "no ingredient")
        ids, source, status = list(reader), "you", "new"
        names = [by_id[i]["name"] for i in ids]
    elif reader:
        ids, source, status = list(reader), "reader", "new"
        names = [by_id[i]["name"] for i in ids]
        if script and set(script) != set(reader):
            check.append("the script's word match says: " + ", ".join(by_id[i]["name"] for i in script))
    elif script:
        ids, source, status = list(script), "script", "new"
        names = [by_id[i]["name"] for i in ids]
        check.append("the reader picked nothing; this is the script's word match"
                     + (f" (words left over: {', '.join(leftover)})" if leftover else ""))
    else:
        ids, source, status, names = [], "reader", "new", []
    for e in script_hits:
        if e["alts"] and e["id"] in ids:
            check.append("another table row has the same name: " + "; ".join(e["alts"]))
    if hint_ids and ids and source != "you":                # ingredients already on the group's visible recipes
        odd = [by_id[i]["name"] for i in ids if i in by_id and i not in hint_ids]
        if odd:
            check.append("not among the ingredients already on these visible recipes: " + ", ".join(odd))
    return {"key": line_key(line), "line": line, "items": names, "ids": ids, "source": source,
            "status": status, "check": check,
            "suggestions": suggest(line, [e["name"] for e in index]) if not ids else []}


def review_row(n, d):
    shown = " + ".join(d["items"]) if d["items"] else "NO MATCH"
    tag = {"saved": " (saved)", "new": ""}[d["status"]]
    sug = f"   did you mean: {', '.join(d['suggestions'])}?" if d["suggestions"] else ""
    chk = f"   CHECK: {'; '.join(d['check'])}" if d["check"] else ""
    return f"{n}. {d['line']}  ->  {shown} [{d['source']}]{tag}{sug}{chk}"


def load_known_group(group):
    """data/ingredients/map/known_ingredients.json -> {ingredient_id: name} for the visible recipes of one group of data/ingredients/map/pending.json,
    or None if the file isn't there. An empty dict means those recipes have no ingredients yet."""
    try:
        data = json.loads(Path(KNOWN_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    chunk = data[(group - 1) * GROUP_SIZE: group * GROUP_SIZE]
    try:                                                     # it must describe the same recipes as data/ingredients/map/pending.json
        pend = json.loads(Path(PENDING_FILE).read_text())[(group - 1) * GROUP_SIZE: group * GROUP_SIZE]
    except (OSError, ValueError, TypeError):
        return None
    if [r.get("recipe_id") for r in chunk if isinstance(r, dict)] != [r.get("recipe_id") for r in pend if isinstance(r, dict)]:
        return None                                          # stale: `pending` was run again since
    names = {}
    for r in chunk:
        if isinstance(r, dict) and isinstance(r.get("ids"), list) and isinstance(r.get("ingredients"), list):
            for i, n in zip(r["ids"], r["ingredients"]):
                if isinstance(i, str) and isinstance(n, str):
                    names[i] = n
    return names


# ---------- recipes (read only) ----------
def scan(table, projection, names):
    items, kwargs = [], {"ProjectionExpression": projection, "ExpressionAttributeNames": names}
    while True:
        resp = table.scan(**kwargs)
        items += resp.get("Items", [])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def is_live(item):
    """Live = shown on the site: visible is true and the recipe is not marked removed."""
    return bool(item.get("visible")) and not item.get("remove")


def read_lines(path):
    p = Path(path)
    return {l.strip() for l in p.read_text().splitlines() if l.strip()} if p.is_file() else set()


def append_lines(path, lines):
    have = read_lines(path)
    new = [l for l in dict.fromkeys(lines) if l not in have]
    if new:
        with open(path, "a") as f:
            f.write("".join(l + "\n" for l in new))
    return len(new)


# ---------- commands ----------
def connect(a, explicit, loaded, recipes=False, ingredients=False):
    region = need(a.region, "region", "DB_REGION_NAME", explicit, loaded)
    if recipes:
        need(a.recipe_table, "recipe table", "RECIPE_TABLE", explicit, loaded)
    if ingredients:
        need(a.ingredient_table, "ingredient table", "INGREDIENT_TABLE", explicit, loaded)
    for t in (a.recipe_table if recipes else None, a.ingredient_table if ingredients else None):
        if t and not TABLE_RE.match(t):
            fail(1, f"invalid table name: {t}")
    import boto3
    return boto3.resource("dynamodb", region_name=region)


def table_rows(db, name):
    return scan(db.Table(name), "ingredient_id, #n", {"#n": "name"})


def cmd_names(a, explicit, loaded):
    db = connect(a, explicit, loaded, ingredients=True)
    names = sorted({r["name"].strip() for r in table_rows(db, a.ingredient_table)
                    if isinstance(r.get("name"), str) and r["name"].strip()}, key=str.lower)
    if not names:
        fail(2, f"no ingredient names found in '{a.ingredient_table}'")
    old = None                                              # the names from the last run, if there was one
    if Path(NAMES_FILE).is_file():
        try:
            data = json.loads(Path(NAMES_FILE).read_text())
            old = {n for n in data if isinstance(n, str)} if isinstance(data, list) else None
        except ValueError:
            old = None
    Path(NAMES_FILE).write_text(json.dumps(names, indent=1, ensure_ascii=False) + "\n")
    added = removed = []
    reread = 0
    if old is not None:
        added = sorted(set(names) - old, key=str.lower)
        removed = sorted(old - set(names), key=str.lower)
        if added or removed:
            # the table changed: forget which live recipes were read, so they are all read again (a slice per run)
            reread = len(read_lines(PROCESSED_FILE))
            if reread:
                Path(PROCESSED_FILE).write_text("")
    print(json.dumps({"count": len(names), "file": str(NAMES_FILE),
                      "changed": bool(added or removed),
                      "added_total": len(added), "added": added[:10],
                      "removed_total": len(removed), "removed": removed[:10],
                      "live_recipes_to_read_again": reread,
                      "note": "large list: the reader has to read all of it" if len(names) > 3000 else None}))


def cmd_pending(a, explicit, loaded):
    if not 1 <= a.limit <= 200:
        fail(1, "--limit must be between 1 and 200")
    db = connect(a, explicit, loaded, recipes=True, ingredients=True)
    items = scan(db.Table(a.recipe_table), "recipe_id, #u, #n, ingredients, #v, #r",
                 {"#u": "url", "#n": "name", "#v": "visible", "#r": "remove"})
    live = [i for i in items if is_live(i) and isinstance(i.get("url"), str) and URL_RE.match(i["url"].strip())]
    if a.url:
        if not URL_RE.match(a.url):
            fail(1, "--url must start with http:// or https:// and have no spaces")
        todo = [i for i in live if normalize_url(i["url"]) == normalize_url(a.url)]
        if not todo:
            fail(2, "no LIVE recipe has that URL (it is hidden, removed, or not in the table)")
    else:
        done = read_lines(PROCESSED_FILE)
        todo = [i for i in live if a.redo or i["recipe_id"] not in done]
    todo = sorted(todo, key=lambda i: i["recipe_id"])
    batch = [{"recipe_id": i["recipe_id"], "name": i.get("name", ""), "url": i["url"].strip()} for i in todo[: a.limit]]
    Path(PENDING_FILE).write_text(json.dumps(batch, indent=2) + "\n")
    # what each of these visible recipes already has associated (ingredient_ids -> names), for the reader and `merge`
    name_by_id = {r["ingredient_id"]: r["name"].strip() for r in table_rows(db, a.ingredient_table)
                  if isinstance(r.get("ingredient_id"), str) and isinstance(r.get("name"), str) and r["name"].strip()}
    known = []
    for b, item in zip(batch, todo[: a.limit]):
        raw = item.get("ingredients")
        ids = [x for x in dict.fromkeys(i for i in raw if isinstance(i, str)) if x in name_by_id] if isinstance(raw, list) else []
        known.append({"recipe_id": b["recipe_id"], "url": b["url"], "ingredients": [name_by_id[x] for x in ids], "ids": ids})
    Path(KNOWN_FILE).write_text(json.dumps(known, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({"recipes_total": len(items), "live_recipes": len(live), "already_read": len(read_lines(PROCESSED_FILE)),
                      "pending_total": len(todo), "written": len(batch), "groups": -(-len(batch) // GROUP_SIZE),
                      "with_known_ingredients": sum(bool(k["ids"]) for k in known),
                      "file": str(PENDING_FILE), "known_file": str(KNOWN_FILE)}))


def cmd_merge(a, explicit, loaded):
    try:
        batch = clean_batch(json.loads(Path(a.file or BATCH_FILE).read_text()))
    except (OSError, ValueError) as e:
        fail(1, f"can't use {a.file or BATCH_FILE}: {e}")
    db = connect(a, explicit, loaded, ingredients=True)
    rows = table_rows(db, a.ingredient_table)
    index = build_index(rows)
    if not index:
        fail(2, f"no usable rows (ingredient_id + name) in '{a.ingredient_table}'")
    known_ids = {r["ingredient_id"] for r in rows if isinstance(r.get("ingredient_id"), str)}
    saved = load_mapper()
    known_names = load_known_group(a.group) if a.group else None     # {id: name} on this group's visible recipes
    hint_ids = set(known_names) if known_names else None

    groups, no_words = {}, []
    for line, names in batch:
        key = line_key(line)
        if key:
            groups.setdefault(key, []).append((line, names))
        elif line not in no_words:
            no_words.append(line)
    fixed_keys = load_fixed()
    decisions = [decide(m, index, saved.get(k), known_ids, fixed_keys.get(k), hint_ids) for k, m in groups.items()]
    not_matched, known_new = [], {}
    if known_names:
        found = {i for d in decisions for i in d["ids"]}
        not_matched = sorted((n for i, n in known_names.items() if i not in found), key=str.lower)
        taken = set(saved) | {d["key"] for d in decisions}
        for i, n in sorted(known_names.items(), key=lambda x: (x[1].lower(), x[0])):   # migrate into the mapper
            k = line_key(n)
            if k and k not in taken and i in known_ids:
                taken.add(k)
                known_new[k] = {"key": k, "line": n, "items": [n], "ids": [i], "source": "known",
                                "updated": date.today().isoformat()}
    review = []
    for n, d in enumerate(decisions, 1):
        d["n"] = n
        review.append(review_row(n, d))
    Path(REVIEW_FILE).write_text(json.dumps({"lines": decisions}, indent=2, ensure_ascii=False) + "\n")

    written = marked = None
    if a.apply:
        entries = dict(saved)
        for d in decisions:
            if d["status"] == "new":
                entries[d["key"]] = {k: d[k] for k in ("key", "line", "items", "ids", "source")}
                entries[d["key"]]["updated"] = date.today().isoformat()
        entries.update(known_new)       # the visible recipes' own ingredients, as name -> itself (never overwrites)
        save_mapper(entries)
        save_fixed({k: v for k, v in fixed_keys.items() if k not in {d["key"] for d in decisions}})   # now in the mapper
        written = str(MAPPER_FILE)
        if a.group:
            try:
                pend = json.loads(Path(PENDING_FILE).read_text())
            except (OSError, ValueError):
                fail(1, f"--group needs {PENDING_FILE} (run `pending` first)")
            chunk = pend[(a.group - 1) * GROUP_SIZE: a.group * GROUP_SIZE]
            if not chunk:
                fail(1, f"no group {a.group} in data/ingredients/map/pending.json")
            marked = append_lines(PROCESSED_FILE, [r["recipe_id"] for r in chunk])
    print(json.dumps({
        "dry_run": not a.apply, "lines_in_batch": len(batch), "distinct_lines": len(decisions),
        "new": sum(d["status"] == "new" for d in decisions), "saved_already": sum(d["status"] == "saved" for d in decisions),
        "needs_check": sum(bool(d["check"]) for d in decisions),
        "no_match": sum(not d["ids"] for d in decisions), "no_ingredient_words": no_words,
        "compared_with_known": bool(known_names),
        "known_not_matched_total": len(not_matched), "known_not_matched": not_matched[:30],
        "known_added_to_mapper" if a.apply else "known_to_add_to_mapper": len(known_new),
        "written": written, "recipes_marked_read": marked, "review": review,
    }, indent=2, ensure_ascii=False))


def cmd_fix(a, explicit, loaded):
    if bool(a.to) == bool(a.none):
        fail(1, "use `fix N --to NAME` (repeat --to for several) or `fix N --none`")
    batch_path = Path(a.file or BATCH_FILE)
    try:
        lines = json.loads(Path(REVIEW_FILE).read_text())["lines"]
    except (OSError, ValueError, KeyError):
        fail(1, f"no review file at {REVIEW_FILE}; run `merge` first")
    L = next((x for x in lines if x.get("n") == a.n), None)
    if not L:
        fail(1, f"no line {a.n} in the last preview (it has {len(lines)} lines)")
    try:
        raw = json.loads(batch_path.read_text())
        clean_batch(raw)
    except (OSError, ValueError) as e:
        fail(1, f"can't use {batch_path}: {e}")
    names, ids = [], []
    if a.to:
        db = connect(a, explicit, loaded, ingredients=True)
        rows = table_rows(db, a.ingredient_table)
        found, unknown = resolve_names([t.strip() for t in a.to], build_index(rows))
        if unknown:
            close = suggest(unknown[0], [r["name"] for r in rows if isinstance(r.get("name"), str)])
            fail(2, f"not an ingredient name in the table: {', '.join(unknown)}"
                 + (f". Did you mean: {', '.join(close)}?" if close else ""))
        names, ids = [e["name"] for e in found], [e["id"] for e in found]
    # 1) the batch file is the corrected end result: every line that says the same thing gets the same items
    changed = [e for e in raw if line_key(e["line"].strip()) == L["key"]]
    if not changed:
        fail(1, f"line {a.n} is not in {batch_path} any more; run `merge` again")
    was = changed[0].get("items", [])
    for e in changed:
        e["items"] = names
    batch_path.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
    fixed = load_fixed()
    fixed[L["key"]] = ids
    save_fixed(fixed)
    # 2) a line that is already saved in the mapper is corrected there too (your fix always wins)
    entries, also_saved = load_mapper(), False
    if L["key"] in entries:
        entries[L["key"]].update(items=names, ids=ids, source="you", updated=date.today().isoformat())
        save_mapper(entries)
        also_saved = True
    print(json.dumps({"fixed_line": L["line"], "now_means": names or "no ingredient", "was": was,
                      "lines_updated_in_batch": len(changed), "batch_file": str(batch_path),
                      "also_updated_saved_mapper": also_saved}, ensure_ascii=False))


def cmd_forget(a, explicit, loaded):
    entries = load_mapper()
    key = line_key(a.phrase)
    gone = entries.pop(key, None) is not None
    if gone:
        save_mapper(entries)
    print(json.dumps({"forgot": gone, "key": key}))


def cmd_sync(a, explicit, loaded):
    """Bring data/ingredients/ingredient_mapper.json in line with the ingredient table and the visible recipes as they are now."""
    db = connect(a, explicit, loaded, recipes=True, ingredients=True)
    name_by_id = {r["ingredient_id"]: r["name"].strip() for r in table_rows(db, a.ingredient_table)
                  if isinstance(r.get("ingredient_id"), str) and isinstance(r.get("name"), str) and r["name"].strip()}
    if not name_by_id:
        fail(2, f"no usable rows (ingredient_id + name) in '{a.ingredient_table}'")
    today = date.today().isoformat()
    created = not Path(MAPPER_FILE).is_file()
    entries = load_mapper()
    out, old_known = {}, {}
    renamed = dropped = trimmed = 0
    attention = []
    for k, e in entries.items():
        if e.get("source") == "known":                       # rebuilt below from the visible recipes
            old_known[k] = e
            continue
        ids = [i for i in e.get("ids", []) if isinstance(i, str)]
        alive = [i for i in ids if i in name_by_id]
        if len(alive) == len(ids):                           # every ingredient still exists: refresh the names
            names = [name_by_id[i] for i in alive]
            if ids and names != e.get("items"):
                renamed += 1
                e = {**e, "items": names, "updated": today}
            out[k] = e
        elif e.get("source") == "you" and alive:             # your fix lost some ingredients: keep the rest
            trimmed += 1
            out[k] = {**e, "ids": alive, "items": [name_by_id[i] for i in alive], "updated": today}
            its = e.get("items", [])
            lost = [n for i, n in zip(ids, its) if i not in name_by_id] if len(its) == len(ids) else []
            attention.append(f"{e['line']}  (your fix lost {', '.join(lost) or str(len(ids) - len(alive)) + ' ingredient(s)'}: no longer in the table)")
        else:                                                # its ingredient was deleted: forget the line
            dropped += 1
            attention.append(f"{e['line']}  (was: {', '.join(e.get('items', [])) or 'none'}; ingredient no longer in the table)")
    # the ingredients that visible recipes have right now: each one's own name -> itself
    items = scan(db.Table(a.recipe_table), "recipe_id, ingredients, #v, #r", {"#v": "visible", "#r": "remove"})
    on_live = {i for it in items if is_live(it) and isinstance(it.get("ingredients"), list)
               for i in it["ingredients"] if isinstance(i, str) and i in name_by_id}
    known = {}
    for i in sorted(on_live, key=lambda i: (name_by_id[i].lower(), i)):
        k = line_key(name_by_id[i])
        if k and k not in out and k not in known:
            old = old_known.get(k)
            same = old and old.get("ids") == [i] and old.get("items") == [name_by_id[i]]
            known[k] = old if same else {"key": k, "line": name_by_id[i], "items": [name_by_id[i]], "ids": [i],
                                         "source": "known", "updated": today}
    out.update(known)
    changed = created or out != entries
    if changed and not a.dry_run:
        save_mapper(out)
    print(json.dumps({"dry_run": a.dry_run, "file": str(MAPPER_FILE), "created": created, "changed": changed,
                      "entries": len(out), "names_refreshed": renamed, "forgotten": dropped, "your_fixes_trimmed": trimmed,
                      "known_before": len(old_known), "known_now": len(known),
                      "needs_attention_total": len(attention), "needs_attention": attention[:20]}, ensure_ascii=False))


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--env-file", help="path to a .env file (default: project folder, then current folder)")
    common.add_argument("--region", default=env_region())
    common.add_argument("--recipe-table", default=os.getenv("RECIPE_TABLE"))
    common.add_argument("--ingredient-table", default=os.getenv("INGREDIENT_TABLE"))
    ap = argparse.ArgumentParser(description="Build a lookup of recipe ingredient lines -> your ingredient table.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("names", parents=[common], help="write your ingredient names to data/ingredients/ingredient_names.json")
    p.set_defaults(fn=cmd_names)
    p = sub.add_parser("pending", parents=[common], help="list LIVE recipes whose pages haven't been read yet")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--redo", action="store_true", help="include recipes that were already read")
    p.add_argument("--url", help="just this one live recipe")
    p.set_defaults(fn=cmd_pending)
    p = sub.add_parser("merge", parents=[common], help="preview (or --apply) data/ingredients/map/ingredients_batch.json")
    p.add_argument("--file", help="default: data/ingredients/map/ingredients_batch.json")
    p.add_argument("--apply", action="store_true", help="add new lines to data/ingredients/ingredient_mapper.json")
    p.add_argument("--group", type=int, help="group N of data/ingredients/map/pending.json: compare with its recipes' known ingredients; with --apply also mark it as read")
    p.set_defaults(fn=cmd_merge)
    p = sub.add_parser("fix", parents=[common], help="correct one numbered line of the last preview")
    p.add_argument("n", type=int)
    p.add_argument("--file", help="the batch file to correct (default: data/ingredients/map/ingredients_batch.json)")
    p.add_argument("--to", action="append", metavar="NAME")
    p.add_argument("--none", action="store_true")
    p.set_defaults(fn=cmd_fix)
    p = sub.add_parser("sync", parents=[common], help="update data/ingredients/ingredient_mapper.json from the ingredient table and visible recipes (creates it if missing)")
    p.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("forget", parents=[common], help="delete a saved line")
    p.add_argument("phrase")
    p.set_defaults(fn=cmd_forget)
    return ap


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file")
    explicit = pre.parse_known_args(argv)[0].env_file
    loaded = load_env(explicit)          # before the parser reads its defaults from the environment
    a = build_parser().parse_args(argv)
    try:
        a.fn(a, explicit, loaded)
    except SystemExit:
        raise
    except Exception as e:  # AWS problems get a short, clear message instead of a traceback
        from botocore.exceptions import BotoCoreError, ClientError
        if isinstance(e, ClientError):
            code = e.response["Error"]["Code"]
            fail(2 if code == "ResourceNotFoundException" else 3,
                 "a table was not found in this region" if code == "ResourceNotFoundException"
                 else f"AWS error ({code}); re-running is safe")
        if isinstance(e, BotoCoreError):
            fail(3, f"{type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
