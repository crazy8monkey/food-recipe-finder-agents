"""Run records: the history archive, the subagent run log, and the shared env-file helper."""
import importlib.util
import io
import json

import pytest

import envfile
import history
import runlog
from conftest import ROOT


def test_history_archive(tmp_path):
    (tmp_path / "brands").mkdir()
    (tmp_path / "brands" / "plan.json").write_text("{}")
    d = history.archive("brands", "run", data_dir=tmp_path)
    m = json.loads((d / "manifest.json").read_text())
    assert [f["file"] for f in m["files"]] == ["brands/plan.json"]       # missing files are skipped
    assert (d / "brands" / "plan.json").read_text() == "{}"


def load_hook():
    spec = importlib.util.spec_from_file_location("runlog_hook", ROOT / ".claude" / "hooks" / "runlog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runlog_hook_and_summary(tmp_path, monkeypatch, capsys):
    hook = load_hook()
    monkeypatch.setattr(hook, "LOG", tmp_path / "agents.jsonl")
    tr = tmp_path / "agent.jsonl"
    msg = {"role": "assistant", "id": "m1", "model": "claude-sonnet-5-6",
           "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100},
           "content": [{"type": "tool_use", "name": "WebSearch"}]}
    tr.write_text(json.dumps({"message": msg}) + "\n" + json.dumps({"message": msg}) + "\nnot json\n")
    for ev in ("SubagentStart", "SubagentStop"):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({
            "hook_event_name": ev, "session_id": "s1", "agent_id": "a1", "agent_type": "brand-scout",
            "agent_transcript_path": str(tr)})))
        hook.main()
    monkeypatch.setattr("sys.stdin", io.StringIO("garbage"))
    hook.main()                                                           # never raises
    runs = runlog.summarize([json.loads(x) for x in (tmp_path / "agents.jsonl").read_text().splitlines()])
    a = runs[0]["by_agent"]["brand-scout"]
    assert a["runs"] == 1 and a["api_calls"] == 1 and a["tokens"]["output"] == 5   # each response counted once
    runlog.main(["--file", str(tmp_path / "agents.jsonl")])
    assert "brand-scout" in capsys.readouterr().out


def test_envfile_helpers(monkeypatch):
    assert envfile.need("x", "region", "DB_REGION_NAME", None, []) == "x"
    with pytest.raises(SystemExit) as e:
        envfile.need(None, "region", "DB_REGION_NAME", None, [])
    assert "DB_REGION_NAME" in str(e.value)
    monkeypatch.setenv("DB_REGION_NAME", "eu-west-1")
    assert envfile.env_region() == "eu-west-1"
