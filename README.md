# Food Recipe Finder: Claude Code skills, subagents, and scripts

Claude Code reads the Markdown files in this repo, researches new recipes from independent food
bloggers, and inserts them into your DynamoDB table (`RECIPE_TABLE` in `.env`) using `scripts/insert_recipes.py`.
It needs a Claude Pro or Max plan (the free plan doesn't include Claude Code) and Python 3.
No Anthropic API key.

## One-time setup
1. Install Claude Code: `curl -fsSL https://claude.ai/install.sh | bash` (macOS/Linux/WSL) or
   `irm https://claude.ai/install.ps1 | iex` (Windows). Run `claude` once and sign in.
2. `pip install -r requirements.txt` (boto3 and python-dotenv).
3. Copy `.env.example` to `.env` and set `RECIPE_TABLE` and `DB_REGION_NAME`.
4. Edit **`criteria.md`**: cuisines, excluded ingredients, blocked sites.
5. Make sure your AWS credentials work (`aws sts get-caller-identity`) and can scan, put items into,
   and describe the table (`dynamodb:Scan`, `PutItem`, `DescribeTable`; `UpdateItem` for
   `/ingredient-workflow` steps 1 and 4).
6. Make sure `ANTHROPIC_API_KEY` is **not** set, or Claude Code bills that key instead of your plan.

## Project layout
```
.claude/skills/<name>/SKILL.md   the slash commands: /recipe-workflow, /ingredient-workflow
.claude/agents/recipes/          the subagents /recipe-workflow calls
.claude/agents/ingredients/      the subagents /ingredient-workflow calls
docs/recipe-research-rules.md    how to find and judge recipes (shared by the research subagents)
criteria.md                      your taste and blocked sites: edit this
scripts/                         refresh_urls.py, insert_recipes.py, mapper.py, filler.py, snapshot.py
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

## How it's built
- **Web research and the database are separate.** The scouts and reviewer can only search the web and
  write their files: they have no shell, so a malicious web page can't make them run commands or reach
  your AWS credentials. The orchestrator validates `data/recipes/recipes.json` strictly before the inserter runs the
  one allowed script. Recipe text never goes on a command line; the script reads the file.
- **The script is the safety net.** It re-validates every item, checks the table is keyed on
  `recipe_id`, scans the table for existing URLs (ignoring `www.`, `http`/`https`, trailing slashes and
  tracking parameters), never overwrites an item, and prints a JSON summary.
- **Item shape** is `build_item()` in `scripts/insert_recipes.py`, matching your `upload_new_recipe`.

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
