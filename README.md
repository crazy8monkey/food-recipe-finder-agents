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
   and describe the table (`dynamodb:Scan`, `PutItem`, `DescribeTable`).
6. Make sure `ANTHROPIC_API_KEY` is **not** set, or Claude Code bills that key instead of your plan.

## Project layout
```
.claude/skills/<name>/SKILL.md   the slash commands: /recipe-workflow, /ingredients
.claude/agents/*.md              the subagents those skills call
docs/recipe-research-rules.md    how to find and judge recipes (shared by the research subagents)
criteria.md                      your taste and blocked sites: edit this
scripts/                         refresh_urls.py, insert_recipes.py, mapper.py, filler.py
data/                            everything generated (gitignored)
```

## Each run
```
claude
> /recipe-workflow cuisine=thai count=5  # sync, research, preview, insert after you approve
```
It refreshes `data/existing_urls.txt` from your table first.

- `dry` (`/recipe-workflow cuisine=thai count=5 dry`) stops at the preview, so you can read
  `data/recipes.json` before anything is saved.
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
| 1. Sync current recipes | `recipe-syncer` | `scripts/refresh_urls.py` only | `data/existing_urls.txt` |
| 2a. Search: about 4 recipes per scout, 2 to 33 scouts in parallel, one angle each (count=100, the max → 33 scouts) | `recipe-scout` | web, read, write | `data/research/scout-N.json` |
| 2b. Merge, de-duplicate, re-open every page | `recipe-reviewer` | web, read, write | `data/recipes.json` |
| 3. Preview, then insert after you say yes | `recipe-inserter` | `scripts/insert_recipes.py --file data/recipes.json` only | DynamoDB |

Between steps the orchestrator validates `data/recipes.json` itself, shows you the dry-run preview, and
waits for your approval. Add `dry` to stop at the preview. Only the inserter can write to the
database, and nothing that reads the web can run a shell command.

## How it's built
- **Web research and the database are separate.** The scouts and reviewer can only search the web and
  write their files: they have no shell, so a malicious web page can't make them run commands or reach
  your AWS credentials. The orchestrator validates `data/recipes.json` strictly before the inserter runs the
  one allowed script. Recipe text never goes on a command line; the script reads the file.
- **The script is the safety net.** It re-validates every item, checks the table is keyed on
  `recipe_id`, scans the table for existing URLs (ignoring `www.`, `http`/`https`, trailing slashes and
  tracking parameters), never overwrites an item, and prints a JSON summary.
- **Item shape** is `build_item()` in `scripts/insert_recipes.py`, matching your `upload_new_recipe`.

## Limits
- **"Independent blogger" is a judgment call.** Spot-check `data/recipes.json` and add sites that slip
  through to the blocked list in `criteria.md`.
- **The agent's own duplicate check is rule-based** (it searches `data/existing_urls.txt`). The script's
  check against the live table is the authoritative one, so a duplicate can waste a slot in a run but
  can't be saved twice.
- **A 30-recipe run opens many pages** and uses a fair chunk of your plan's usage. Use a small `count`
  while testing.

## No Claude plan?
Paste `docs/recipe-research-rules.md` and `criteria.md` into a claude.ai chat, ask for
`cuisine=thai count=10`, save the JSON array as `data/recipes.json`, then run the insert script yourself.
