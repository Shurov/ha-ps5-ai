"""Resolve only non-conflicting manifest properties after an upstream merge."""
import json
import subprocess
import sys
from pathlib import Path

path = sys.argv[1]
def stage(number):
    return json.loads(subprocess.check_output(["git", "show", f":{number}:{path}"], text=True))

base, ours, theirs = (stage(i) for i in (1, 2, 3))
missing = object()
result = {}
for key in dict.fromkeys([*base, *ours, *theirs]):
    b, o, t = (obj.get(key, missing) for obj in (base, ours, theirs))
    if key == "version":
        value = o  # The workflow sets the final four-part version afterwards.
    elif o == t or t == b:
        value = o
    elif o == b:
        value = t
    else:
        raise SystemExit(f"Manifest property needs manual resolution: {key}")
    if value is not missing:
        result[key] = value
Path(path).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
