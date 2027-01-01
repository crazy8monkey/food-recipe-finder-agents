#!/usr/bin/env python3
"""Run history: a dated copy of each run's results, so nothing is lost when the next run overwrites them.

Each copy is a folder data/history/<UTC time>-<workflow>-<what>/ with the files and a manifest.json
(when, what, each file's sha1 and size). The database-write commands save one automatically right after
they write (brands.py insert --yes / undo --yes, snapshot.py fill-apply --yes / fill-undo --yes /
rules-apply, insert_recipes.py), so there is always a record of what I approved and what was written.
Read-only towards the database; it only copies local files.

  python3 scripts/history.py save brands|ingredients|recipes   copy that workflow's current results
  python3 scripts/history.py list [--last 20]                  the saved runs, newest last
"""
import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
HISTORY = DATA / "history"
KEEP = 500          # newest folders kept; older ones are deleted

FILES = {
    "brands": ["brands/plan.json", "brands/new_brands.json", "brands/saved_brand_matches.json",
               "brands/saved_brand_images.json", "brands/insert_plan.json", "brands/brands.json", "brands/report.md"],
    "ingredients": ["ingredients/snapshot/this_run.json", "ingredients/snapshot/report.md",
                    "ingredients/snapshot/rules_final.json", "ingredients/snapshot/fill_plan.json"],
    "recipes": ["recipes/recipes.json"],
}


def archive(workflow, what="run", files=None, note=None, data_dir=None):
    """Copy files (paths under data/) into a new history folder; returns it. Missing files are skipped."""
    data = Path(data_dir) if data_dir else DATA
    hist = data / "history"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = hist / f"{stamp}-{workflow}-{what}"
    dest.mkdir(parents=True, exist_ok=False)
    manifest = {"saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "workflow": workflow,
                "what": what, "note": note, "files": []}
    for rel in files if files is not None else FILES[workflow]:
        src = Path(rel) if Path(rel).is_absolute() else data / rel
        if not src.is_file():
            continue
        name = src.relative_to(data).as_posix() if src.is_relative_to(data) else src.name
        out = dest / name
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
        manifest["files"].append({"file": name, "bytes": src.stat().st_size,
                                  "sha1": hashlib.sha1(src.read_bytes()).hexdigest()})
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
    old = sorted(p for p in hist.iterdir() if p.is_dir())
    for p in old[:-KEEP]:
        shutil.rmtree(p, ignore_errors=True)
    return dest


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("save")
    p.add_argument("workflow", choices=sorted(FILES))
    p.add_argument("--note")
    p = sub.add_parser("list")
    p.add_argument("--last", type=int, default=20)
    a = ap.parse_args(argv)
    if a.cmd == "save":
        d = archive(a.workflow, "run", note=a.note)
        m = json.loads((d / "manifest.json").read_text())
        print(json.dumps({"saved": d.relative_to(ROOT).as_posix(), "files": [f["file"] for f in m["files"]]}))
        return
    if not HISTORY.is_dir():
        print("no history yet")
        return
    for d in sorted(p for p in HISTORY.iterdir() if p.is_dir())[-a.last:]:
        try:
            m = json.loads((d / "manifest.json").read_text())
        except (OSError, ValueError):
            continue
        print(f"{d.name}  {len(m['files'])} files" + (f"  ({m['note']})" if m.get("note") else ""))


if __name__ == "__main__":
    sys.exit(main())
