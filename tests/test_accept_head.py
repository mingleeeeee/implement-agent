import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("accept_head", Path(__file__).parent.parent / "scripts" / "accept_head.py")
ah = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ah)
OLD, NEW = "a" * 40, "b" * 40


def run_dir(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"repo": "o/r", "pr_number": 7, "head_sha": OLD, "rounds": [{"head_sha": OLD}], "t": "日本"}), encoding="utf-8")
    return tmp_path


def fake(head=NEW, status="ahead"):
    return lambda *a: head if "/pulls/" in a[1] else status


def test_only_the_top_level_head_changes(tmp_path):
    d = run_dir(tmp_path)
    assert ah.accept(d, ask=fake()) == (OLD, NEW)
    got = json.loads((d / "state.json").read_text(encoding="utf-8"))
    assert got == {"repo": "o/r", "pr_number": 7, "head_sha": NEW, "rounds": [{"head_sha": OLD}], "t": "日本"}
    assert json.loads((d / "state.json.bak-sync").read_text(encoding="utf-8"))["head_sha"] == OLD


@pytest.mark.parametrize("head,ask", [("c" * 40, fake()), ("", fake(status="diverged")), ("bbb", fake())])
def test_another_commit_or_a_force_push_is_refused(tmp_path, head, ask):
    d = run_dir(tmp_path)
    before = (d / "state.json").read_bytes()
    with pytest.raises(SystemExit, match="refused"):
        ah.accept(d, head, ask=ask)
    assert (d / "state.json").read_bytes() == before
