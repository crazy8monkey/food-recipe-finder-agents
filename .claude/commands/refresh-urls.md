---
description: Save every recipe URL already in my DynamoDB table to existing_urls.txt
allowed-tools: Bash(python3 scripts/refresh_urls.py)
---
Run this exactly (the script reads the table and region from `.env` itself; never read `.env` yourself):

```bash
python3 scripts/refresh_urls.py
```

Tell me the one-line result it prints. If it fails, show the error and stop; don't try other AWS
commands, and never run anything that writes or deletes data.
