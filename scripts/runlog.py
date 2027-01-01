#!/usr/bin/env python3
"""What each run's agents cost: reads data/runs/agents.jsonl (written by .claude/hooks/runlog.py) and
prints, per session (one workflow run), how many of each agent ran, their time, API calls, tool calls
and tokens by model. Read-only; no database, no web.

  python3 scripts/runlog.py              the last 5 sessions
  python3 scripts/runlog.py --last 20
  python3 scripts/runlog.py --session ID
  python3 scripts/runlog.py --json       the same, as JSON
"""
import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "runs" / "agents.jsonl"
KINDS = ("input", "output", "cache_write", "cache_read")


def ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def summarize(rows):
    sessions = {}
    starts = {}
    for r in rows:
        sid = r.get("session") or "?"
        s = sessions.setdefault(sid, {"session": sid, "first": r.get("t"), "last": r.get("t"),
                                      "agents": defaultdict(lambda: {"runs": 0, "seconds": 0, "api_calls": 0,
                                                                     "tool_calls": 0, "tokens": dict.fromkeys(KINDS, 0),
                                                                     "models": defaultdict(int)})})
        s["last"] = r.get("t") or s["last"]
        if r.get("event") == "SubagentStart":
            starts[r.get("agent_id")] = ts(r.get("t"))
            continue
        if r.get("event") != "SubagentStop":
            continue
        a = s["agents"][r.get("agent") or "?"]
        a["runs"] += 1
        t0, t1 = starts.pop(r.get("agent_id"), None), ts(r.get("t"))
        if t0 and t1:
            a["seconds"] += int((t1 - t0).total_seconds())
        a["api_calls"] += r.get("api_calls") or 0
        a["tool_calls"] += r.get("tool_calls") or 0
        for k in KINDS:
            a["tokens"][k] += (r.get("tokens") or {}).get(k, 0)
        for m, n in (r.get("models") or {}).items():
            a["models"][m] += n
    out = []
    for s in sessions.values():
        agents = {k: {**v, "models": dict(v["models"])} for k, v in sorted(s["agents"].items())}
        total = {k: sum(v["tokens"][k] for v in agents.values()) for k in KINDS}
        out.append({"session": s["session"], "first": s["first"], "last": s["last"],
                    "agents_run": sum(v["runs"] for v in agents.values()), "tokens": total, "by_agent": agents})
    return sorted(out, key=lambda s: s["first"] or "")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--last", type=int, default=5)
    ap.add_argument("--session")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--file", default=str(LOG), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    p = Path(a.file)
    rows = []
    if p.is_file():
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    runs = summarize(rows)
    runs = [r for r in runs if r["session"] == a.session] if a.session else runs[-a.last:]
    if a.json:
        print(json.dumps(runs, indent=1))
        return
    if not runs:
        print(f"no agent runs recorded yet in {p}")
        return
    for r in runs:
        t = r["tokens"]
        print(f"session {r['session']}  {r['first']} → {r['last']}  agents: {r['agents_run']}  "
              f"tokens in {t['input']:,} / out {t['output']:,} / cache write {t['cache_write']:,} / cache read {t['cache_read']:,}")
        for name, v in r["by_agent"].items():
            models = ", ".join(f"{m}×{n}" for m, n in v["models"].items()) or "-"
            print(f"  {name:24} runs {v['runs']:>3}  {v['seconds']:>6}s  api {v['api_calls']:>5}  tools {v['tool_calls']:>5}  "
                  f"out {v['tokens']['output']:>9,}  in+cache {v['tokens']['input'] + v['tokens']['cache_write'] + v['tokens']['cache_read']:>12,}  {models}")


if __name__ == "__main__":
    main()
