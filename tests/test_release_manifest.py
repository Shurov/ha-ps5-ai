"""Check manifest conflict resolution preserves changes and refuses collisions."""
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "resolve_manifest_merge.py"


def run_merge(tmp_path, monkeypatch, base, ours, theirs):
    path = tmp_path / "manifest.json"
    stages = {f":{number}:{path}": json.dumps(value) for number, value in enumerate((base, ours, theirs), 1)}
    monkeypatch.setattr(subprocess, "check_output", lambda args, **kwargs: stages[args[-1]])
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), str(path)])
    runpy.run_path(str(SCRIPT), run_name="__main__")
    return json.loads(path.read_text())


def test_manifest_merge_keeps_fork_version_and_upstream_changes(tmp_path, monkeypatch):
    base = {"version": "0.3.8", "name": "upstream", "config_flow": True}
    ours = {**base, "version": "0.3.8.2", "name": "fork"}
    theirs = {**base, "version": "0.3.9", "iot_class": "local_polling"}
    assert run_merge(tmp_path, monkeypatch, base, ours, theirs) == {
        "version": "0.3.8.2", "name": "fork", "config_flow": True, "iot_class": "local_polling"
    }


def test_manifest_merge_rejects_conflicting_non_version_changes(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="name"):
        run_merge(tmp_path, monkeypatch, {"name": "base"}, {"name": "fork"}, {"name": "upstream"})
