#!/usr/bin/env python3
"""SubagentStart / SubagentStop hook: one line per event in data/runs/agents.jsonl, so every run has a
record of which agents ran, how long each took, its model and its tokens (read from the agent's own
transcript when it stops). Summarize with `python3 scripts/runlog.py`. Never blocks anything: any
problem is ignored and it always exits 0."""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
LOG = ROOT / "data" / "runs" / "agents.jsonl"


def usage(path):
    """Tokens and models from an agent transcript (each API response counted once)."""
    tot, models, seen = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}, {}, set()
    turns = tools = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m = d.get("message") if isinstance(d, dict) else None
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            for c in m.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    tools += 1
            key = m.get("id") or d.get("requestId") or d.get("uuid")
            u = m.get("usage")
            if not isinstance(u, dict) or key in seen:
                continue
            seen.add(key)
            turns += 1
            models[m.get("model") or "?"] = models.get(m.get("model") or "?", 0) + 1
            tot["input"] += int(u.get("input_tokens") or 0)
            tot["output"] += int(u.get("output_tokens") or 0)
            tot["cache_write"] += int(u.get("cache_creation_input_tokens") or 0)
            tot["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
    return {"tokens": tot, "models": models, "api_calls": turns, "tool_calls": tools}


def main():
    try:
        d = json.loads(sys.stdin.read() or "{}")
        row = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "event": d.get("hook_event_name"),
               "session": d.get("session_id"), "agent_id": d.get("agent_id"), "agent": d.get("agent_type")}
        tp = d.get("agent_transcript_path")
        if row["event"] == "SubagentStop" and tp and Path(tp).is_file():
            row.update(usage(tp))
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except Exception:
        pass


if __name__ == "__main__":
    main()
