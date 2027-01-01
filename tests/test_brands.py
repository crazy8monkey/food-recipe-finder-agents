"""scripts/brands.py: validation, duplicates, and the approve-then-save rules of `insert` (moto DynamoDB)."""
import json
from datetime import timedelta

import pytest

import brands as b
from conftest import REGION, make_table

T = ["--region", REGION, "--brand-table", "brands"]


@pytest.fixture
def paths(tmp_path, monkeypatch):
    d = tmp_path / "brands"
    monkeypatch.setattr(b, "BRANDS_DIR", d)
    monkeypatch.setattr(b, "GROUPS_DIR", d / "groups")
    monkeypatch.setattr(b, "RESEARCH_DIR", d / "research")
    for n in ("PLAN", "IDS", "NEW", "IMAGES", "MATCHES", "INSERT_PLAN", "BRANDS", "SITES", "PREVIOUS", "REPORT", "EXISTING"):
        monkeypatch.setattr(b, f"{n}_FILE", d / getattr(b, f"{n}_FILE").name)
    monkeypatch.setattr(b, "EXISTING_TXT", d / "existing_brands.txt")
    d.mkdir()
    return d


def write(path, data):
    path.write_text(json.dumps(data))


@pytest.fixture
def table(aws, paths):
    t = make_table(aws, "brands")
    t.put_item(Item={"brand_id": "1", "name": "Red Boat", "url": "https://redboatfishsauce.com",
                     "selling_ingredients": ["i1", "i9"]})        # i9 is no longer in my ingredient table
    t.put_item(Item={"brand_id": "2", "name": "Omsom", "url": "https://omsom.com", "selling_ingredients": ["i3"],
                     "image": "https://omsom.com/logo.png"})
    write(b.IDS_FILE, {"Fish Sauce": ["i1"], "Gochujang": ["i3", "i6"], "Flaky Sea Salt": ["i4"]})
    write(b.PLAN_FILE, {"created_at": b.now().isoformat(timespec="seconds")})
    write(b.NEW_FILE, [{"name": "Fresh One", "url": "https://fresh.org", "selling_ingredients": ["i4"],
                        "image": "https://fresh.org/logo.png"}])
    write(b.MATCHES_FILE, [{"brand_id": "2", "name": "Omsom", "add": {"i6": {"ingredient": "Gochujang"}}}])
    return t


def cli(capsys, *args):
    b.main(list(args) + T)
    return json.loads(capsys.readouterr().out)


def refused(capsys, *args):
    with pytest.raises(SystemExit) as e:
        b.main(list(args) + T)
    assert e.value.code != 0
    return capsys.readouterr().err


def items(t):
    return {i["name"]: i for i in t.scan()["Items"]}


# ---------- pure helpers ----------
def good_brand(**kw):
    x = {"brand": "Fresh One", "website": "https://fresh.org", "about_url": "https://fresh.org/about",
         "product_url": "https://fresh.org/p", "product_name": "Salt", "size": "small", "owner": "the Lee family",
         "parent_company": None, "us_online": True, "where_to_buy": ["own shop"], "evidence": "family-owned since 2010"}
    x.update(kw)
    return x


NO_BLOCKS = {"parent": {"nestle"}, "store": {"kirkland"}}


def test_clean_brand_accepts_a_good_brand():
    out, why = b.clean_brand(good_brand(), NO_BLOCKS)
    assert why is None and out["main_url"] == "https://fresh.org/"


@pytest.mark.parametrize("kw,reason", [
    ({"website": "https://www.amazon.com/fresh"}, "marketplace"),
    ({"parent_company": "Big Foods Inc"}, "owned by"),
    ({"about_url": "https://elsewhere.com/about"}, "own website"),
    ({"us_online": False}, "not buyable"),
    ({"size": "huge"}, "size"),
    ({"brand": "Kirkland Salt"}, "store brand"),
    ({"owner": "Nestle"}, "blocked parent"),
    ({"extra": "field"}, "fields must be exactly"),
    ({"product_url": "javascript:alert(1)"}, "http(s) URL"),
])
def test_clean_brand_rejects(kw, reason):
    out, why = b.clean_brand(good_brand(**kw), NO_BLOCKS)
    assert out is None and reason in why


def test_url_helpers():
    assert b.main_url("https://www.Example.com/shop/x?y=1") == "https://www.example.com/"
    assert b.host_of("https://www.example.com/a") == "example.com"
    assert b.own_site("https://cdn.example.com/logo.png", "https://example.com/")
    assert b.own_site("https://example.com/logo.png", "https://shop.example.com/")
    assert not b.own_site("https://images.squarespace-cdn.com/x.png", "https://example.com/")
    assert not b.own_site("https://notexample.com/x.png", "https://example.com/")
    assert b.unwrap("https://i0.wp.com/example.com/wp-content/logo.png") == "https://example.com/wp-content/logo.png"
    assert b.unwrap("https://example.com/logo.png") == "https://example.com/logo.png"


def test_logo_finder_prefers_json_ld():
    f = b.LogoFinder()
    f.feed('<script type="application/ld+json">{"@type":"Organization","logo":"/img/logo.png"}</script>'
           '<img class="site-logo" src="/other.svg"><link rel="icon" href="/favicon.ico">')
    assert f.candidates("https://example.com/")[0] == "https://example.com/img/logo.png"


def test_read_saved_ignores_logo_urls_as_websites(aws):
    t = make_table(aws, "brands")
    t.put_item(Item={"brand_id": "1", "name": "A", "url": "https://a.com", "image": "https://cdn.other.com/a.png"})
    _, brands, _ = b.read_saved(t)
    assert brands[0]["main_urls"] == ["https://a.com/"] and brands[0]["image"] == "https://cdn.other.com/a.png"


# ---------- insert: preview, then save only that preview ----------
def test_yes_needs_a_preview(table, capsys):
    assert "--dry-run` first" in refused(capsys, "insert", "--yes")


def test_needs_exactly_one_mode(table, capsys):
    refused(capsys, "insert")
    refused(capsys, "insert", "--dry-run", "--yes")


def test_dry_run_writes_nothing(table, capsys):
    before = items(table)
    out = cli(capsys, "insert", "--dry-run")
    assert out["new_ready"] == 1 and out["updates_ready"] == 2
    assert out["ingredients_removed"] == 1 and out["ingredients_added"] == 1
    assert items(table) == before


def test_yes_saves_the_preview(table, capsys):
    cli(capsys, "insert", "--dry-run")
    out = cli(capsys, "insert", "--yes")
    assert out["saved"] == 1 and out["updated"] == 2
    now = items(table)
    new = now["Fresh One"]
    assert set(new) == {"brand_id", "name", "selling_ingredients", "url", "image"}
    assert len(new["brand_id"]) == 36 and new["selling_ingredients"] == ["i4"]
    assert now["Red Boat"]["selling_ingredients"] == ["i1"]            # i9 left my table
    assert now["Omsom"]["selling_ingredients"] == ["i3", "i6"]         # found selling Gochujang (i6) too
    assert now["Omsom"]["image"] == "https://omsom.com/logo.png"       # untouched
    assert json.loads(b.MATCHES_FILE.read_text()) == []                # what was added is done


def test_a_preview_is_saved_only_once(table, capsys):
    cli(capsys, "insert", "--dry-run")
    cli(capsys, "insert", "--yes")
    assert "already saved" in refused(capsys, "insert", "--yes")
    assert len(items(table)) == 3


def test_changed_source_after_preview_is_refused(table, capsys):
    cli(capsys, "insert", "--dry-run")
    write(b.NEW_FILE, [{"name": "Sneaky", "url": "https://sneaky.com", "selling_ingredients": ["i1"]}])
    assert "changed since the preview" in refused(capsys, "insert", "--yes")
    assert "Sneaky" not in items(table)


def test_edited_preview_is_refused(table, capsys):
    cli(capsys, "insert", "--dry-run")
    plan = json.loads(b.INSERT_PLAN_FILE.read_text())
    plan["rows"][0]["item"]["url"] = "https://evil.example"
    write(b.INSERT_PLAN_FILE, plan)
    assert "preview file was changed" in refused(capsys, "insert", "--yes")


def test_skip(table, capsys):
    cli(capsys, "insert", "--dry-run")
    out = cli(capsys, "insert", "--yes", "--skip", "1")
    assert out["saved"] == 0 and out["skipped"] == 1 and "Fresh One" not in items(table)
    cli(capsys, "insert", "--dry-run")
    assert "nothing ready to save is numbered 99" in refused(capsys, "insert", "--yes", "--skip", "99")


def test_brand_changed_after_preview_is_not_updated(table, capsys):
    cli(capsys, "insert", "--dry-run")
    table.update_item(Key={"brand_id": "1"}, UpdateExpression="SET selling_ingredients = :s",
                      ExpressionAttributeValues={":s": ["i1", "i9", "i4"]})   # I edited it meanwhile
    cli(capsys, "insert", "--yes")
    assert items(table)["Red Boat"]["selling_ingredients"] == ["i1", "i9", "i4"]


def test_a_brand_saved_meanwhile_is_not_saved_twice(table, capsys):
    cli(capsys, "insert", "--dry-run")
    table.put_item(Item={"brand_id": "9", "name": "Fresh One", "url": "https://fresh.org"})
    out = cli(capsys, "insert", "--yes")
    assert out["saved"] == 0
    assert sum(i["name"] == "Fresh One" for i in table.scan()["Items"]) == 1


@pytest.mark.parametrize("brand,why", [
    ({"name": "Red Boat", "url": "https://redboat2.com", "selling_ingredients": ["i1"]}, "already saved"),
    ({"name": "New Co", "url": "https://www.omsom.com/shop", "selling_ingredients": ["i1"]}, "already saved"),
    ({"name": "New Co", "url": "https://new.co", "selling_ingredients": ["i404"]}, "isn't in my ingredient table"),
    ({"name": "New Co", "url": "ftp://new.co", "selling_ingredients": ["i1"]}, "http(s) URL"),
    ({"name": "New Co", "url": "https://new.co", "selling_ingredients": ["i1"], "brand_id": "x"}, "needs exactly"),
])
def test_bad_new_brands_are_not_ready(table, capsys, brand, why):
    write(b.NEW_FILE, [brand])
    out = cli(capsys, "insert", "--dry-run")
    assert out["new_ready"] == 0 and why in out["not_saved_reasons"][0][0]


def test_listed_twice(table, capsys):
    one = {"name": "New Co", "url": "https://new.co", "selling_ingredients": ["i1"]}
    write(b.NEW_FILE, [one, dict(one, url="https://new.co/shop")])
    out = cli(capsys, "insert", "--dry-run")
    assert out["new_ready"] == 1 and "listed twice" in out["not_saved_reasons"][0][0]


def test_removal_blocked_when_ingredient_ids_are_stale(table, capsys):
    write(b.PLAN_FILE, {"created_at": (b.now() - timedelta(hours=b.PLAN_MAX_AGE_HOURS + 1)).isoformat()})
    out = cli(capsys, "insert", "--dry-run")
    assert out["ingredients_removed"] == 0 and "older than" in out["removal_blocked"]


def test_removal_blocked_on_a_mass_removal(table, capsys):
    for k in range(6):
        table.put_item(Item={"brand_id": f"x{k}", "name": f"B{k}", "url": f"https://b{k}.com",
                             "selling_ingredients": [f"gone{k}"]})
    out = cli(capsys, "insert", "--dry-run")
    assert out["ingredients_removed"] == 0 and "looks like a bad read" in out["removal_blocked"]


def test_off_site_logo_is_replaced_only_if_unchanged(table, capsys):
    table.update_item(Key={"brand_id": "1"}, UpdateExpression="SET image = :i",
                      ExpressionAttributeValues={":i": "https://i0.wp.com/redboatfishsauce.com/logo.png"})
    write(b.IMAGES_FILE, [{"brand_id": "1", "name": "Red Boat", "image": "https://redboatfishsauce.com/logo.png"},
                          {"brand_id": "2", "name": "Omsom", "image": "https://omsom.com/new.png"}])
    out = cli(capsys, "insert", "--dry-run")
    assert out["logos_replaced_on_saved_brands"] == 1
    cli(capsys, "insert", "--yes")
    now = items(table)
    assert now["Red Boat"]["image"] == "https://redboatfishsauce.com/logo.png"
    assert now["Omsom"]["image"] == "https://omsom.com/logo.png"       # an own-site logo is never replaced


def test_wrong_key_schema_is_refused(aws, paths, capsys):
    make_table(aws, "brands", key="id")
    write(b.NEW_FILE, [])
    assert "keyed on brand_id" in refused(capsys, "insert", "--dry-run")


# ---------- check: scouts' files are untrusted ----------
def test_check_rejects_bad_and_duplicate_brands(table, capsys):
    cli(capsys, "sync")
    write(b.PLAN_FILE, {"created_at": b.now().isoformat(), "groups": 1, "count": None})
    b.GROUPS_DIR.mkdir()
    b.RESEARCH_DIR.mkdir()
    write(b.group_file(1), {"group": 1, "ingredients": ["Flaky Sea Salt", "Fish Sauce"], "known_brands": []})
    write(b.scout_file(1), {"group": 1, "ingredients": [
        {"ingredient": "Flaky Sea Salt", "status": "found", "note": "", "brands": [
            good_brand(), good_brand(brand="Amazon Salt", website="https://amazon.com/salt",
                                     about_url="https://amazon.com/about")]},
        {"ingredient": "Fish Sauce", "status": "found", "note": "", "brands": [
            good_brand(brand="Red Boat", website="https://redboatfishsauce.com",
                       about_url="https://redboatfishsauce.com/about")]},
        {"ingredient": "Not My Ingredient", "status": "found", "note": "", "brands": [
            good_brand(brand="Other", website="https://other.com", about_url="https://other.com/a")]},
    ]})
    b.main(["check", "--groups", "1", "--no-url-check"])
    capsys.readouterr()
    new = json.loads(b.NEW_FILE.read_text())
    assert [n["name"] for n in new] == ["Fresh One"]
    assert new[0]["selling_ingredients"] == ["i4"] and new[0]["url"] == "https://fresh.org"


# ---------- undo: reverse an applied preview, leaving anything changed since alone ----------
def test_undo_reverses_a_save(table, capsys):
    before = items(table)
    cli(capsys, "insert", "--dry-run")
    cli(capsys, "insert", "--yes")
    assert "--dry-run` first" in refused(capsys, "undo", "--yes")
    out = cli(capsys, "undo", "--dry-run")
    assert out["delete"] == 1 and out["revert"] == 2
    out = cli(capsys, "undo", "--yes")
    assert out["deleted"] == 1 and out["reverted"] == 2
    assert items(table) == before
    assert "already undone" in refused(capsys, "undo", "--dry-run")
    assert list((b.BRANDS_DIR.parent / "history").glob("*-brands-undo/brands/insert_plan.json"))


def test_undo_leaves_changed_brands_alone(table, capsys):
    cli(capsys, "insert", "--dry-run")
    cli(capsys, "insert", "--yes")
    new_id = items(table)["Fresh One"]["brand_id"]
    table.update_item(Key={"brand_id": new_id}, UpdateExpression="SET selling_ingredients = :s",
                      ExpressionAttributeValues={":s": ["i4", "i1"]})          # I edited it after saving
    cli(capsys, "undo", "--dry-run")
    out = cli(capsys, "undo", "--yes")
    assert out["deleted"] == 0 and out["changed_since"] == 1
    assert items(table)["Fresh One"]["selling_ingredients"] == ["i4", "i1"]


def test_undo_needs_an_applied_preview(table, capsys):
    cli(capsys, "insert", "--dry-run")
    assert "never saved" in refused(capsys, "undo", "--dry-run")


def test_every_save_is_kept_in_history(table, capsys):
    cli(capsys, "insert", "--dry-run")
    out = cli(capsys, "insert", "--yes")
    kept = list((b.BRANDS_DIR.parent / "history").glob("*-brands-insert"))
    assert len(kept) == 1 and out["history"]
    m = json.loads((kept[0] / "manifest.json").read_text())
    assert "brands/insert_plan.json" in [f["file"] for f in m["files"]]
