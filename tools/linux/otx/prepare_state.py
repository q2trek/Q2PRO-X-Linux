#!/usr/bin/env python3
"""Mark a generated test package verified for installer tests."""
import argparse
import fcntl
import json
from pathlib import Path
import re


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--homedir", required=True, type=Path)
    args = parser.parse_args()
    root = args.homedir / "baseq2/q2pro-x/otx"
    path = root / "current.json"
    with (root / ".updater.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        doc = json.loads(path.read_bytes())
        active = doc["active"]
        if not re.fullmatch(r"otx-test-linux-[1-9][0-9]*", active):
            parser.error("current.json does not name a generated Linux test package")
        manifest = json.loads((root / "runtime/versions" / active / "manifest.json").read_bytes())
        if manifest["package_id"] != active or manifest["os"] != "linux":
            parser.error("active generation and test manifest disagree")
        doc["verified"] = True
        temp = path.with_suffix(".json.tmp")
        try:
            temp.write_text(json.dumps(doc) + "\n", encoding="utf-8")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        print(active)


if __name__ == "__main__":
    main()
