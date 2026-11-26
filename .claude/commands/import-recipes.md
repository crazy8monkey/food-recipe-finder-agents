---
description: Insert an existing recipes.json into my DynamoDB table (previews first, then asks me to confirm)
allowed-tools: Read, Bash(python3 scripts/insert_recipes.py --file recipes.json:*)
---
The script reads the table and region from `.env` itself; never read `.env` yourself.

1. Read `recipes.json`. Check it is a JSON array and every item has non-empty single-line string
   `name` and `blogger` and a `url` starting `http://` or `https://`. If not, list the problems and stop.
2. Preview with a dry run (this reads the table but writes nothing, including `existing_urls.txt`):

```bash
python3 scripts/insert_recipes.py --file recipes.json --dry-run
```

3. Show me the result: which table, which recipes are new (`new_names`), which would be skipped as
   duplicates (`duplicate_names`), and anything invalid. Then ask me to confirm. Do nothing until I say yes.
4. After I confirm, run the same command without `--dry-run`. It inserts the new recipes and appends
   their URLs to `existing_urls.txt`. Report what was saved (`saved`) and how many URLs were added to
   the file (`urls_file_added`).

Never read, print, or write AWS credentials, and never look in `~/.aws`.
