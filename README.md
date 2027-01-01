# Food Recipe Finder: Claude Code skills, subagents, and scripts

Claude Code reads the Markdown files in this repo, researches new recipes from independent food
bloggers, and inserts them into your DynamoDB table (`RECIPE_TABLE` in `.env`) using `scripts/insert_recipes.py`.
It needs a Claude Pro or Max plan (the free plan doesn't include Claude Code) and Python 3.
No Anthropic API key.

## One-time setup
1. Install Claude Code: `curl -fsSL https://claude.ai/install.sh | bash` (macOS/Linux/WSL) or
   `irm https://claude.ai/install.ps1 | iex` (Windows). Run `claude` once and sign in.
2. `pip install -r requirements.txt` (boto3 and python-dotenv, pinned to tested major versions).
   For the tests: `pip install -r requirements-dev.txt`.
3. Copy `.env.example` to `.env` and set `DB_REGION_NAME`, `RECIPE_TABLE`, `INGREDIENT_TABLE` and
   `BRAND_TABLE` (your brands table, for `/brand-workflow`).
4. Edit **`criteria.md`**: cuisines, excluded ingredients, blocked sites.
5. Make sure your AWS credentials work (`aws sts get-caller-identity`) and give them only what the
   workflows need: `docs/aws-iam-policy.json` is a least-privilege policy for the three tables (replace
   `REGION`, `ACCOUNT_ID` and the table names; drop the `BrandUndoOnly` statement if you never want
   `brands.py undo` to delete). Also turn on **point-in-time recovery** for the three tables (DynamoDB
   console → table → Backups), so any write can be rolled back to a moment up to 35 days ago.
6. Make sure `ANTHROPIC_API_KEY` is **not** set, or Claude Code bills that key instead of your plan.

## Project layout
```
.claude/skills/<name>/SKILL.md   the slash commands: /recipe-workflow, /ingredient-workflow, /brand-workflow [count=N]
.claude/agents/recipes/          the subagents /recipe-workflow calls
.claude/agents/ingredients/      the subagents /ingredient-workflow calls
.claude/agents/brands/           the subagents /brand-workflow calls
docs/recipe-research-rules.md    how to find and judge recipes (shared by the research subagents)
docs/brand-research-rules.md     how to find and judge independent brands (shared by the brand scouts)
criteria.md                      your taste, blocked sites, and blocked brand owners: edit this
scripts/                         refresh_urls.py, insert_recipes.py, mapper.py, filler.py, snapshot.py, brands.py
.claude/settings.json            permission rules and the guard hook (see "How it's built")
.claude/hooks/guard.py           the guard: enforces the safety rules on every tool call
.claude/hooks/runlog.py          logs every subagent run (time, model, tokens) to data/runs/agents.jsonl
scripts/envfile.py               .env loading, shared by every script
scripts/history.py, evals.py, runlog.py   run history, quality checks, and cost per run (below)
docs/aws-iam-policy.json         least-privilege AWS policy for the three tables
tests/                           pytest + moto tests (python3 -m pytest); CI runs them on every push
data/                            everything generated (gitignored)
```

## Each run
```
claude
> /recipe-workflow cuisine=thai count=5  # sync, research, preview, insert after you approve
```
It refreshes `data/recipes/existing_urls.txt` from your table first.

- `dry` (`/recipe-workflow cuisine=thai count=5 dry`) stops at the preview, so you can read
  `data/recipes/recipes.json` before anything is saved.
- Run the scripts yourself any time:
  `python3 scripts/refresh_urls.py` · `python3 scripts/insert_recipes.py --dry-run` ·
  `python3 scripts/insert_recipes.py -i` (previews, asks, then inserts)
- Nothing goes live on its own: new recipes are inserted with `visible=False`. Review them in your
  admin before publishing.

## Multi-agent workflow: `/recipe-workflow`
```
> /recipe-workflow cuisine=thai count=10
```
The skill is an orchestrator with no web or shell access. It hands each step to a specialist
subagent in `.claude/agents/`, each with only the tools it needs:

| Step | Agent | Can use | Writes |
|---|---|---|---|
| 1. Sync current recipes | `recipe-syncer` | `scripts/refresh_urls.py` only | `data/recipes/existing_urls.txt` |
| 2a. Search: about 4 recipes per scout, 2 to 33 scouts in parallel, one angle each (count=100, the max → 33 scouts) | `recipe-scout` | web, read, write | `data/recipes/research/scout-N.json` |
| 2b. Merge, de-duplicate, re-open every page | `recipe-reviewer` | web, read, write | `data/recipes/recipes.json` |
| 3. Preview, then insert after you say yes | `recipe-inserter` | `scripts/insert_recipes.py --file data/recipes/recipes.json` only | DynamoDB |

Between steps the orchestrator validates `data/recipes/recipes.json` itself, shows you the dry-run preview, and
waits for your approval. Add `dry` to stop at the preview. Only the inserter can write to the
database, and nothing that reads the web can run a shell command.

## Ingredient snapshot: `/ingredient-workflow`
```
> /ingredient-workflow count=50
```
`count` (max 100) is the only argument: how many hidden recipes with no ingredients each run handles
(pages read, then filled after your yes).
Writes to the database only to add a missing `updated_at` (step 1, automatic) and to fill hidden recipes (step 4, after your yes). Compares the ingredient list on each visible recipe's web page with the ingredients mapped to
it in your database, built to keep up with hundreds of thousands of recipes:

| Step | Who | Can use | Writes |
|---|---|---|---|
| 1. Latest ingredient names, visible recipes (parallel scan, only what changed), missing `updated_at` added, hidden recipes with no ingredients, most pages read by script | `ingredient-syncer` | `mapper.py names`, `snapshot.py sync / stamp --yes / fill-sync / fetch / todo` | `data/ingredients/ingredient_names.json`, `data/ingredients/snapshot/snapshot.db`, `todo.json` |
| 2. Pages the script couldn't read, 10 per reader, all in parallel | `ingredient-reader` (mode `snapshot`) | web, read, write | `data/ingredients/snapshot/reader-K.json` |
| 2. Compare only what changed | orchestrator | `snapshot.py build` (no database) | `this_run.json`, `report.md` |
| 3a. Every line in the snapshot that doesn't map, plus saved rules whose line was on a page read this run (to review), ranked, in groups of 150 | orchestrator | `snapshot.py rules-input` | `rules_input-K.json` |
| 3b. Propose mapping rules, one agent per group, all in parallel (waves of 20) | `ingredient-rule-maker` | read, write (no shell, no web) | `rules_proposed-K.json` |
| 3c. Final rules: every group merged, validated, numbered, with each rule's effect, plus saved rules to remove (their line is on no page in the snapshot, or an ingredient is gone from your table); then ask you | orchestrator | `snapshot.py rules-check --groups R` | `rules_final.json` |
| 3d. Only after your yes: save the rules, remove the stale ones, compare again | orchestrator | `snapshot.py rules-apply`, `build --groups 0` | `data/ingredients/ingredient_mapper.json` (backup first) |
| 4. Hidden recipes with no ingredients: map the author's ingredients (with the rules), ask you, then save them | `ingredient-filler` (mode plan, then mode fill after your yes) | `snapshot.py fill-plan`, then `fill-apply --yes` | `fill_plan.json`; your recipe table: `ingredients` + `updated_at` on those recipes only |

- **Storage:** a local SQLite database (`data/ingredients/snapshot/snapshot.db`, about 2 KB per recipe), so each run
  updates rows instead of rewriting huge files.
- **Your manual cleanups** are detected by a fingerprint of each recipe's ingredients and only those
  recipes are compared again.
- **`updated_at` (optional, per recipe):** recipes your API changes carry `updated_at`; older ones don't need
  it. As soon as some recipes have it, scans become incremental: each run reads only recipes updated since
  the last run, so edits and hides made through your API show up right away. A full scan every 7 days (or
  `full`) catches the rest: recipes with no `updated_at` that were edited outside the API, and deleted
  recipes. Formats: ISO 8601 text (`2026-12-16T18:04:00Z`, with an offset, or no zone) or epoch seconds /
  milliseconds; the script detects which.
- **Hidden recipes (step 4):** the syncer also lists hidden recipes with no ingredients (`fill-sync`, a
  full scan every run), and up to `count` of their pages are read each run with the others (script
  first, readers for the rest). Their unmapped lines go to the rule makers too. `fill-plan` maps each one
  (your fixes, reader picks, rules, mapper, word match) and marks it ready if at least half its lines map; at most `count` go into each run's plan.
  `fill-apply` writes only after your yes, with the same database-side check as `scripts/filler.py`: still
  hidden, not removed, still no ingredients. It never changes `visible`.
- **Filling in `updated_at` (step 1, automatic):** right after the scan, existing visible recipes that
  have none get it, as the time it's written (`2026-12-17T18:04:00Z`, like `insert_recipes.py`), every
  run without asking. Each write is conditional
  in DynamoDB (`attribute_exists(recipe_id) AND attribute_not_exists(updated_at)`), so it never overwrites
  a timestamp your API set and never recreates a deleted recipe. Large backfills stop after 8 minutes and
  continue next run. Hidden recipes aren't in the snapshot, so they aren't stamped.
- **Pages:** a script reads the schema.org recipe data most blogs publish (24 at a time, at most 2 per site):
  up to 1000 visible recipes' pages per run (8 minutes) plus up to `count` hidden ones; agents read up to
  50 visible and `count` hidden pages the script couldn't. Scans are full or incremental automatically.
- **Output:** `this_run.json` (and `snapshot.py export`, run by hand: `comparison.jsonl`, one recipe per line) use
  `{"recipe", "author_ingredients", "food_recipe_finder_ingredients"}`; `report.md` lists the 200 recipes
  that differ most and the page lines with no ingredient in your table.
- **Mapping rules (step 3):** a rule maps every page line with the same normalized key (for example
  `scallion`) to exact names from your ingredient table, or to no ingredient. The script rejects names
  that aren't in your table and keys that weren't candidates, and never replaces your own fixes (source
  `you`). Rules rank below your fixes and the readers' picks, and above everything else. Saved rules whose line is on a page read in the run go back to the rule makers, who
  keep or update them. Each run also proposes
  removing saved rules whose line is no longer on any recipe page in the snapshot, or that map to an
  ingredient no longer in your table (removed with the new rules, after your yes). To undo, copy the
  `ingredient_mapper.backup-*.json` file back over `ingredient_mapper.json`.

## Independent ingredient brands: `/brand-workflow`
Finds independent brands (craft, small, or mid-size; never owned by a conglomerate, never a store brand)
for every ingredient in your ingredient table, buyable online in the US, that aren't already in your
brands table (`BRAND_TABLE`), and saves them there **only after you approve** a preview. `[count=N]`: without it, a run
searches only ingredients with no brands yet and updates saved brands; `count=N` finds N new brands,
matched to your current ingredients.

| Step | Agent | Can use | Writes |
|---|---|---|---|
| 1. Your ingredients (name and `ingredient_id`, read-only scan); the ones with no brands yet (plus `count` to look for more), similar ones grouped, 20 per group | `brand-syncer` | `brands.py plan` | `data/brands/ingredient_ids.json`, `data/brands/groups/group-K.json` |
| 1. Then: the brands already saved in your brands table (read-only scan), with what each sells | `saved-brands-syncer` | `brands.py sync` | `data/brands/existing_brands.json`, `existing_brands.txt` |
| 2. Search each group's ingredients for new brands (skipping saved ones), one scout per group, all in parallel (waves of 20) | `brand-scout` | web, read, grep, write | `data/brands/research/scout-K.json` |
| 3. Validate every brand, open every website, About page and product page, compare with the last run | orchestrator | `brands.py check --groups R` | `data/brands/new_brands.json`, `brands.json`, `report.md`, `brand_sites.txt` (last run: `brands.previous.json`) |
| 4. Preview new brands and updates to saved brands' `selling_ingredients`, then save them after you say yes | `brand-inserter` | `brands.py insert --dry-run`, then `insert --yes` | `insert_plan.json`; your brands table: `{brand_id, name, selling_ingredients, url, image}` |

- **Commodity basics are skipped** (water, plain salt, eggs, fresh produce, meat, seafood, herbs); pantry
  goods where small brands differ (flaky salt, oils, spices, sauces…) are searched.
- **Up to 5 brands per ingredient**, verified ones first. A brand whose page doesn't exist is rejected; a
  site that blocks scripts is kept, marked `unverified`.
- **Matched to your ingredients:** `data/brands/new_brands.json` has one entry per new brand:
  `{"name": "brand name", "url": "https://www.blah.com", "selling_ingredients": ["ingredient_id", ...]}`,
  where `url` is the brand's main URL and `selling_ingredients` are the ids of every one of your
  ingredients it was found for.
- **Saving:** step 4 previews, then (after your yes, minus any numbers you leave out) puts each brand as
  `{"brand_id": "<new uuid4>", "name": "...", "selling_ingredients": ["ingredient_id", ...], "url": "https://...", "image": "https://.../logo.png"}`.
  The brands table must be keyed on `brand_id` (string), with no sort key. Conditional put: it never overwrites
  an item. It re-reads the table first and skips anything saved meanwhile.
- **Logos (`image`):** the script finds each brand's logo on its home page (schema.org logo, `og:logo`,
  an image named logo, then the site icon) and keeps only a URL **on the brand's own website** (its
  domain or a subdomain; WordPress `i0.wp.com/<site>/…` links are turned back into the site's own URL;
  other CDNs and site builders are skipped), checked to really be an image. New brands are saved with
  `image`; saved brands without one, or with one from another host, get the site's logo in step 4 (up to
  300 per run; a logo already on the brand's site is never replaced; sites with no logo found are retried
  after 30 days).
- **Keeping saved brands current:** when an ingredient is removed from your ingredient table, step 4
  proposes removing its `ingredient_id` from every saved brand's `selling_ingredients` (refused for the
  run if the ids are over a day old or over half look gone). New ingredients are searched first; when a
  scout finds an already-saved brand selling one, step 4 proposes adding it to that brand
  (`saved_brand_matches.json`). Both are numbered with the new brands, after your yes, and each update
  only goes through if that brand's list is unchanged since the preview.
- **No duplicates:** a brand already in your brands table (same name, or same website) is skipped by
  the scouts and rejected by the script. The sync reads the name from `name`, `brand`, `brand_name`, or
  `title`, and every URL saved on the item (as its main URL).
- **Main URLs:** the script saves the main URL (home page) of every URL found: each brand's `main_url`
  and `product_main_url` in `brands.json`, every one of them in its `main_urls`, and the brands' own home
  pages, one per line, in `data/brands/brand_sites.txt`.
- **Blocked owners and store brands** are in `criteria.md` under `## Brands`; edit them there. The
  script checks every brand name and owner against them.
- **Built for 1000+ ingredients:** without `count`, a run searches only ingredients with no brands yet
  (never searched, i.e. new or their scout failed; none found 60+ days ago); `count=N` (max 1000) finds
  N new brands instead: about N/2 ingredients are searched (no brands yet first, then ones that have
  some), and at most N new brands are kept, a brand for several ingredients counting once. Commodity basics are never searched
  again. The first run searches everything (1000 ingredients ≈ 50 scouts in 3 waves); later runs only
  what's new, unless you pass `count`. Similar ingredients
  share a scout (one brand site serves several), each scout gets the brands already found for its
  ingredients so it only looks for others, and only the pages of brands found this run are opened.
  `brands.json` keeps every brand found and not saved yet, across runs.

## How it's built
- **Web research and the database are separate.** The scouts and reviewer can only search the web and
  write their files: they have no shell, so a malicious web page can't make them run commands or reach
  your AWS credentials. The orchestrator validates `data/recipes/recipes.json` strictly before the inserter runs the
  one allowed script. Recipe text never goes on a command line; the script reads the file.
- **The script is the safety net.** It re-validates every item, checks the table is keyed on
  `recipe_id`, scans the table for existing URLs (ignoring `www.`, `http`/`https`, trailing slashes and
  tracking parameters), never overwrites an item, and prints a JSON summary.
- **The rules are enforced, not only written down.** `.claude/settings.json` denies reading `.env` and
  `~/.aws` and the `aws` CLI, and runs `.claude/hooks/guard.py` before every shell command and file
  read or write. The guard refuses `.env`, `~/.aws` and AWS keys in any command, `insert_recipes.py --table`,
  inline boto3 writes, and database-write commands chained with other commands. It **always asks you**
  before a database write (`insert_recipes.py` without `--dry-run`, `snapshot.py fill-apply --yes`,
  `brands.py insert --yes`, `filler.py match --apply`), even when an agent's tools allow it, so each save
  needs your yes in chat *and* at the prompt; `snapshot.py stamp --yes` is left alone (it's automatic).
  Subagents may write only under `data/`, and the web-reading ones only their own files (`brand-scout`:
  `data/brands/research/scout-K.json`; `recipe-scout`: `data/recipes/research/scout-N.json`;
  `recipe-reviewer`: `data/recipes/recipes.json`; `ingredient-reader`: its reader and batch files;
  `ingredient-rule-maker`: `rules_proposed-K.json`). Review or turn it off with `/hooks`.
- **Tests.** `pip install -r requirements-dev.txt`, then `python3 -m pytest`. They use moto (a fake
  DynamoDB), never read `.env`, and never touch `data/`. They cover the guard's decisions, every agent and
  skill frontmatter, `brands.py` validation, duplicates and its preview/approve/save rules, and the
  conditional writes of `snapshot.py fill-apply` and `stamp`. `.github/workflows/tests.yml` runs them on each push.
- **Item shape** is `build_item()` in `scripts/insert_recipes.py`, matching your `upload_new_recipe`.

## Records, undo, quality, and cost
- **History.** Every database write keeps a dated copy of what you approved and what was written in
  `data/history/<time>-<workflow>-<what>/` (with a manifest of sha1s): `insert_recipes.py`,
  `brands.py insert --yes` / `undo --yes`, `snapshot.py fill-apply --yes` / `fill-undo --yes`, and
  `rules-apply`. `python3 scripts/history.py list` shows them; `history.py save brands|ingredients|recipes`
  copies a workflow's current files by hand. The newest 500 are kept.
- **Undo.** `python3 scripts/brands.py undo --dry-run` shows how the last brand save would be reversed
  (new brands deleted, saved brands' `selling_ingredients` and `image` put back); `--yes` does it after
  you approve. `python3 scripts/snapshot.py fill-undo --dry-run` / `--yes` removes the ingredients the
  last `fill-apply` set. Pass `--plan data/history/.../insert_plan.json` (or `fill_plan.json`) for an
  older save. Both change only items still exactly as that save left them, so anything you edited
  since is left alone and reported. Recipe inserts have no undo script (they're saved hidden; delete
  them in your table, or use point-in-time recovery).
- **Quality (evals).** `python3 scripts/evals.py` measures the agents against your own later decisions,
  not made-up answers: mapping rules you later corrected (and how often the rule makers agreed with your
  own fixes), filled recipes you edited before publishing, saved brands you deleted or renamed, and saved
  recipes you removed. It reads local files only (run the syncs first) and writes `data/evals/report.md`.
  If `kept_share` drops after you change a prompt or an agent's model, look closer.
- **Models and limits.** Every agent sets `model:` and `maxTurns:` in its file: haiku for the agents
  that only run a script, sonnet for the web scouts, reader, reviewer and rule maker. Change them there.
- **Cost per run.** `python3 scripts/runlog.py` shows, per session, how many of each agent ran, their
  time, API calls, tool calls, and tokens by model (from the hook's log in `data/runs/agents.jsonl`).

## Limits
- **"Independent blogger" is a judgment call.** Spot-check `data/recipes/recipes.json` and add sites that slip
  through to the blocked list in `criteria.md`.
- **The agent's own duplicate check is rule-based** (it searches `data/recipes/existing_urls.txt`). The script's
  check against the live table is the authoritative one, so a duplicate can waste a slot in a run but
  can't be saved twice.
- **A 30-recipe run opens many pages** and uses a fair chunk of your plan's usage. Use a small `count`
  while testing.

## No Claude plan?
Paste `docs/recipe-research-rules.md` and `criteria.md` into a claude.ai chat, ask for
`cuisine=thai count=10`, save the JSON array as `data/recipes/recipes.json`, then run the insert script yourself.
