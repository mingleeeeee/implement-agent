"""After the lead pushed a sync commit to a run's PR: let `implement.ps1 -Continue` go on from that commit.

  python scripts/accept_head.py <run folder> [--head <sha>]

Sets the top-level `head_sha` of the run's state.json, nothing else (the review history has fields of the same name).
Without --head it takes the PR's current head from GitHub. The new head must contain the old one, so a force-push or a
different branch is refused. The old file stays as state.json.bak-sync.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout.strip()


def accept(run: Path, head: str = "", ask=gh) -> tuple[str, str]:
    f = run / "state.json"
    raw = f.read_bytes()
    state = json.loads(raw.decode("utf-8-sig"))
    old, repo = state["head_sha"], state["repo"]
    now = ask("api", f"repos/{repo}/pulls/{state['pr_number']}", "--jq", ".head.sha")
    head = head or now
    if not re.fullmatch(r"[0-9a-f]{40}", head) or head != now:
        raise SystemExit(f"refused: {head[:10]} is not the head of PR #{state['pr_number']} ({now[:10]})")
    if head == old:
        return old, head
    status = ask("api", f"repos/{repo}/compare/{old}...{head}", "--jq", ".status")
    if status != "ahead":
        raise SystemExit(f"refused: {head[:10]} does not contain {old[:10]} ({status})")
    shutil.copyfile(f, f.with_name("state.json.bak-sync"))
    state["head_sha"] = head
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    f.write_bytes(bom + (json.dumps(state, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return old, head


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("run", type=Path)
    a.add_argument("--head", default="")
    args = a.parse_args()
    print("%s -> %s" % accept(args.run, args.head))
    sys.exit(0)
