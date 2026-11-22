# Food Recipe Finder: Markdown agent + insert script

Claude Code reads the Markdown files in this repo, researches new recipes from independent food
bloggers, and inserts them into the DynamoDB table you name using `scripts/insert_recipes.py`.
It needs a Claude Pro or Max plan (the free plan doesn't include Claude Code), Python 3, and the
`aws` CLI. No Anthropic API key.

## One-time setup
1. Install Claude Code: `curl -fsSL https://claude.ai/install.sh | bash` (macOS/Linux/WSL) or
   `irm https://claude.ai/install.ps1 | iex` (Windows). Run `claude` once and sign in.
2. `pip install -r requirements.txt` (just boto3).
3. Copy `.env.example` to `.env` and set `RECIPE_TABLE` and `AWS_REGION`.
4. Edit **`criteria.md`**: cuisines, excluded ingredients, blocked sites.
5. Make sure your AWS credentials work (`aws sts get-caller-identity`) and can scan, put items into,
   and describe the table (`dynamodb:Scan`, `PutItem`, `DescribeTable`).
6. Make sure `ANTHROPIC_API_KEY` is **not** set, or Claude Code bills that key instead of your plan.

## Each run
```
claude
> /refresh-urls                          # saves your current URLs to existing_urls.txt
> /find-recipes cuisine=thai count=5     # researches, then inserts into your table
```
Pick the table per run with `table=`: `/find-recipes cuisine=thai count=5 table=recipe_list_dev`
(run `/refresh-urls table=recipe_list_dev` first so the "already have" list matches that table).

- `dry` (`/find-recipes cuisine=thai count=5 dry`) researches only, so you can read `recipes.json`
  before anything is saved.
- `/import-recipes` inserts an existing `recipes.json`: it previews (what's new, what's a duplicate),
  asks you to confirm, then saves.
- Run the script yourself any time:
  `python3 scripts/insert_recipes.py --dry-run`
- Nothing goes live on its own: new recipes are inserted with `visible=False`. Review them in your
  admin before publishing.

## How it's built
- **Web research and the database are separate.** The `recipe-researcher` subagent can only search the
  web and write `recipes.json`: it has no shell, so a malicious web page can't make it run commands
  or reach your AWS credentials. The main command validates `recipes.json` strictly, then runs the one
  allowed script. Recipe text never goes on a command line; the script reads the file.
- **The script is the safety net.** It re-validates every item, checks the table is keyed on
  `recipe_id`, scans the table for existing URLs (ignoring `www.`, `http`/`https`, trailing slashes and
  tracking parameters), never overwrites an item, and prints a JSON summary.
- **Item shape** is `build_item()` in `scripts/insert_recipes.py`, matching your `upload_new_recipe`.

## Limits
- **"Independent blogger" is a judgment call.** Spot-check `recipes.json` and add sites that slip
  through to the blocked list in `criteria.md`.
- **The agent's own duplicate check is rule-based** (it searches `existing_urls.txt`). The script's
  check against the live table is the authoritative one, so a duplicate can waste a slot in a run but
  can't be saved twice.
- **A 30-recipe run opens many pages** and uses a fair chunk of your plan's usage. Use a small `count`
  while testing, and run `/refresh-urls` again after each save.
- **No confirmation step in `/find-recipes`.** Use `dry` while you tune `criteria.md`.
- The `/refresh-urls` redirect (`> existing_urls.txt`) may ask for your approval. You can also run its
  `aws dynamodb scan ...` line yourself.

## Tests
```
pip install -r requirements-dev.txt
pytest
```
They run the script against a mocked DynamoDB, so they need no AWS access.

## No Claude plan?
Paste `agents/recipe-finder-agent.md` and `criteria.md` into a claude.ai chat, ask for
`cuisine=thai count=10`, save the JSON array as `recipes.json`, then run the insert script yourself.
