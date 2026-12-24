import json

import pytest

from agent import core

VCFG = {
    "source_extensions": [".py", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx"],
    "non_source_prefixes": ["tests/", "e2e/", "docs/"],
}


# --- task and branch naming -------------------------------------------------------------------------------


def test_task_title_takes_first_line_without_heading_marks():
    assert core.task_title("\n\n## Add CSV export\nmore text") == "Add CSV export"
    assert core.task_title("") == "untitled task"
    long = "x" * 100
    assert len(core.task_title(long)) == 72 and core.task_title(long).endswith("…")


def test_task_title_skips_the_lines_for_the_runner():
    # 2026-12-17: two cards with the same Reference-Branch got the same branch name from that line
    assert core.task_title("Reference-Branch: bundle/c-r3\n\n# C-06: case documents\n") == "C-06: case documents"
    assert core.task_title("Stack-On: impl-agent/20261217-x\nReference-Branch: a\n# T") == "T"
    assert core.task_title("Reference-Branch: a\n") == "untitled task"
    assert core.task_title("Reference code is old") == "Reference code is old"


def test_slugify_ascii_and_japanese():
    assert core.slugify("Add CSV export (audit log)!") == "add-csv-export-audit-log"
    assert core.slugify("監査ログを直す") == "task"
    assert len(core.slugify("a" * 100)) == 40


def test_branch_name_appends_suffix_when_taken():
    taken = {"impl-agent/20261214-fix-login", "impl-agent/20261214-fix-login-2"}
    assert core.branch_name("impl-agent/", "20261214-101500", "Fix login") == "impl-agent/20261214-fix-login"
    assert core.branch_name("impl-agent/", "20261214-101500", "Fix login", taken) == "impl-agent/20261214-fix-login-3"


@pytest.mark.parametrize("branch", ["staging", "main", "impl-agent/", "feature/x", "impl-agent/../staging",
                                    "impl-agent/x y", "impl-agent/staging", "impl-agent/a.lock"])
def test_check_branch_safe_refuses(branch):
    with pytest.raises(core.UnsafeBranch):
        core.check_branch_safe(branch, "impl-agent/", ["main", "staging"])


def test_check_branch_safe_accepts_own_branch():
    core.check_branch_safe("impl-agent/20261214-fix-login", "impl-agent/", ["main", "staging"])


def test_task_from_issue():
    t = core.task_from_issue({"number": 5, "title": "Fix it", "body": "details", "url": "https://x/5"})
    assert t.startswith("Fix it\n") and "#5" in t and t.endswith("details")


# --- changed files and the unit-test rule -----------------------------------------------------------------


def test_classify_changes_follows_the_hook_rule():
    source, tests = core.classify_changes(
        ["app/a.py", "tests/test_a.py", "docs/x.py", "README.md", "extension/src/b.js",
         "extension/test/b.test.mjs", "services/automation/test_c.py", "tests/web_ui.cjs"], VCFG)
    assert source == ["app/a.py", "extension/src/b.js"]
    assert tests == ["tests/test_a.py", "extension/test/b.test.mjs", "services/automation/test_c.py", "tests/web_ui.cjs"]


def test_test_commands_split_python_and_node_and_skip_cjs():
    cmds = core.test_commands(["tests/test_b.py", "tests/test_a.py", "tests/conftest.py", "tests/web_ui.cjs",
                               "extension/test/x.test.mjs"])
    assert cmds == [["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_a.py", "tests/test_b.py"],
                    ["node", "--test", "extension/test/x.test.mjs"]]
    assert core.test_commands([]) == []


def test_many_changed_test_files_run_in_parallel():
    few = core.test_commands([f"tests/test_{i}.py" for i in range(3)])[0]
    many = core.test_commands([f"tests/test_{i}.py" for i in range(4)])[0]
    assert "-n" not in few
    assert many[:9] == ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "4", "--dist"]
    assert many[-1] == "tests/test_3.py"


def test_pass_line_pytest_and_node():
    out = "....\n========= 12 passed, 1 skipped in 3.21s =========\n"
    assert core.pass_line(out) == "12 passed, 1 skipped in 3.21s"
    assert core.pass_line("FAILED tests/test_a.py::t - x\n1 failed, 3 passed in 0.5s") == "1 failed, 3 passed in 0.5s"
    assert core.pass_line("ℹ tests 4\nℹ pass 4\nℹ fail 0\n") == "node: 4 pass, 0 fail"
    assert core.pass_line("nothing") == ""


def test_failed_tests():
    out = "FAILED tests/test_a.py::test_x - AssertionError\nFAILED tests/test_b.py::test_y\nok"
    assert core.failed_tests(out) == ["tests/test_a.py::test_x", "tests/test_b.py::test_y"]


# --- stream-json tracker ----------------------------------------------------------------------------------


def _ev(**kw):
    return json.dumps(kw)


def test_stream_tracker_todos_and_result():
    t = core.StreamTracker()
    todos = [{"content": "Write code", "activeForm": "Writing code", "status": "in_progress"},
             {"content": "Write tests", "status": "pending"}]
    t.feed("not json")
    t.feed(_ev(type="assistant", message={"content": [{"type": "tool_use", "name": "TodoWrite", "input": {"todos": todos}}]}))
    t.feed(_ev(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {}}, {"type": "text", "text": "done"}]}))
    assert t.take_todo_update() == "⏳ Writing code\n▫️ Write tests"
    assert t.take_todo_update() is None
    t.feed(_ev(type="assistant", message={"content": [{"type": "tool_use", "name": "TodoWrite", "input": {"todos": todos}}]}))
    assert t.take_todo_update() is None  # same list again is not a change
    assert t.summary()["finished"] is False and t.summary()["is_error"] is True
    t.feed(_ev(type="result", subtype="success", is_error=False, total_cost_usd=1.25, num_turns=9, duration_ms=125000, result="All done"))
    s = t.summary()
    assert s == {"finished": True, "is_error": False, "subtype": "success", "cost_usd": 1.25, "turns": 9,
                 "duration_s": 125, "tool_calls": 3, "result_text": "All done", "refused": False, "api_error_status": None}


def test_stream_tracker_adds_up_a_run_that_ends_more_than_once():
    # Real run 20261214-050717: a background task woke Claude twice; the ledger kept only the last part (3 turns, 34 s).
    t = core.StreamTracker()
    t.feed(_ev(type="result", subtype="success", is_error=False, total_cost_usd=2.6333, num_turns=44, duration_ms=919042, result="a"))
    t.feed(_ev(type="result", subtype="success", is_error=False, total_cost_usd=3.2871, num_turns=2, duration_ms=3335, result="b"))
    t.feed(_ev(type="result", subtype="error_during_execution", is_error=True, total_cost_usd=4.0652, num_turns=3, duration_ms=34203))
    s = t.summary()
    assert s["cost_usd"] == 4.0652  # cumulative, so the last (largest) total, not the sum
    assert s["turns"] == 49 and s["duration_s"] == 957
    assert s["subtype"] == "error_during_execution" and s["is_error"] is True  # outcome is the last part's


# --- pr.json, commit message, PR body ---------------------------------------------------------------------


def test_normalize_pr_defaults_and_types():
    pr = core.normalize_pr(None, "# Fix login\nbody")
    assert pr["title"] == "Fix login" and pr["done"] is False and pr["valid"] is False
    pr = core.normalize_pr({"title": "  T  x ", "summary": "S", "tests": ["a", 3], "test_result": 5, "done": "yes"}, "task")
    assert pr == {"title": "T x", "summary": "S", "tests": ["a"], "test_result": "", "done": False, "valid": True}
    assert core.normalize_pr({"title": "T", "done": True}, "")["done"] is True


def test_commit_message_has_title_summary_and_trailer():
    pr = {"title": "Add export", "summary": "First para.\n\nSecond para."}
    msg = core.commit_message(pr, "Task: https://x/1", "Co-Authored-By: X <x@y>")
    assert msg == "Add export\n\nFirst para.\n\nTask: https://x/1\n\nCo-Authored-By: X <x@y>\n"


def _verify(ok=True):
    return {"rule_ok": True, "changed_tests": [{"cmd": ["python", "-m", "pytest", "tests/test_a.py"], "code": 0 if ok else 1,
                                                "pass_line": "3 passed" if ok else "1 failed"}],
            "full_suite": {"command": "pytest", "code": 1, "pass_line": "1 failed, 99 passed", "failed": ["tests/test_z.py::t"]}}


def test_verify_ok():
    assert core.verify_ok(_verify(True))
    assert not core.verify_ok(_verify(False))
    assert not core.verify_ok({"rule_ok": False, "changed_tests": []})


def test_pr_body_lists_tests_gate_and_cost():
    state = {"run_id": "r1", "task": "do it", "cost_usd": 2.5, "round": 1}
    body = core.pr_body({"summary": "S", "test_result": "3 passed", "done": True}, _verify(), state, "FOOT")
    assert "✅ `python -m pytest tests/test_a.py` → 3 passed" in body
    assert "⚠️ full suite" in body and "FAILED `tests/test_z.py::t`" in body
    assert "merge_ok" in body and "never merges" in body and "fix round 1" in body and "$2.50" in body and body.rstrip().endswith("FOOT")
    assert "<details>" in body and "not finished" not in body
    body = core.pr_body({"summary": "S", "done": False}, {"rule_ok": False, "rule_message": "no tests"}, {"issue_url": "https://i"}, "F")
    assert "Task: https://i" in body and "⚠️ no tests" in body and "not finished" in body


# --- review gate ------------------------------------------------------------------------------------------


def test_review_record_only_for_the_exact_head():
    ledger = {"prs": {"77": {"last_reviewed_sha": "abc", "verdict": "merge_ok"}}}
    assert core.review_record(ledger, 77, "abc")["verdict"] == "merge_ok"
    assert core.review_record(ledger, 77, "def") is None
    assert core.review_record(ledger, 78, "abc") is None
    assert core.review_record(None, 77, "abc") is None
    assert core.review_record(ledger, 77, "") is None


@pytest.mark.parametrize("stage,ok,verdict,rnd,done,action", [
    ("pre", True, None, 0, True, "review"),
    ("pre", False, None, 0, True, "fix"),
    ("pre", False, None, 2, True, "stop"),
    ("pre", True, None, 0, False, "stop"),
    ("post", True, "merge_ok", 0, True, "ready"),
    ("post", True, "merge_ok", 2, True, "ready"),
    ("post", True, "merge_after_fixes", 1, True, "fix"),
    ("post", True, "block", 0, True, "fix"),
    ("post", True, "merge_after_fixes", 2, True, "stop"),
    ("post", True, "hold", 0, True, "stop"),
    ("post", True, "needs_human", 0, True, "stop"),
    ("post", True, "missing", 0, True, "stop"),
])
def test_decide(stage, ok, verdict, rnd, done, action):
    review = None if verdict in (None, "missing") else {"verdict": verdict}
    assert core.decide(stage, _verify(ok), review, rnd, 2, done)["action"] == action


def test_decide_fixes_findings_left_on_a_pass_when_asked():
    # a merge_ok that still lists findings: every finding gets fixed
    review = {"verdict": "merge_ok", "last_findings": [{"severity": "minor"}, {"severity": "minor"}, {"severity": "nit"}]}
    d = core.decide("post", _verify(True), review, 0, 2, fix_findings=True)
    assert d["action"] == "fix" and "3 finding(s)" in d["reason"]
    assert core.decide("post", _verify(True), review, 1, 2, fix_findings=True)["action"] == "fix"
    d = core.decide("post", _verify(True), review, 2, 2, fix_findings=True)
    assert d["action"] == "ready" and "3 finding(s) left after 2 fix round(s)" in d["reason"]
    assert core.decide("post", _verify(True), review, 0, 2)["action"] == "ready"  # off: a pass is a pass
    clean = {"verdict": "merge_ok", "last_findings": []}
    assert core.decide("post", _verify(True), clean, 0, 2, fix_findings=True) == {"action": "ready", "reason": "review verdict merge_ok"}
    junk = {"verdict": "merge_ok", "last_findings": ["not a finding"]}
    assert core.decide("post", _verify(True), junk, 0, 2, fix_findings=True)["action"] == "ready"
    # an unfinished task still stops, whatever the findings
    assert core.decide("post", _verify(True), review, 0, 2, done=False, fix_findings=True)["action"] == "stop"


def test_after_the_fix_rounds_allowed_after_a_pass_a_pass_is_ready():
    review = {"verdict": "merge_ok", "last_findings": [{"severity": "nit", "title": "x"}]}
    first = core.decide("post", _verify(True), review, 1, 3, fix_findings=True)
    assert first["action"] == "fix" and core.fixes_after_pass([first]) == 1
    d = core.decide("post", _verify(True), review, 2, 3, fix_findings=True, after_pass_left=False)
    assert d["action"] == "ready" and "1 finding(s) left after 2 fix round(s)" in d["reason"]
    # a review that does not pass, and failing tests, still get every round
    assert core.decide("post", _verify(True), {"verdict": "merge_after_fixes"}, 2, 3, fix_findings=True, after_pass_left=False)["action"] == "fix"
    assert core.decide("post", _verify(False), review, 2, 3, fix_findings=True, after_pass_left=False)["action"] == "fix"
    assert core.fixes_after_pass([{"action": "fix", "reason": "review verdict merge_after_fixes"}, {"action": "review"}, None]) == 0
    assert core.fixes_after_pass(None) == 0


def test_decide_never_merges_failing_tests():
    assert core.decide("post", _verify(False), {"verdict": "merge_ok"}, 0, 2)["action"] == "fix"
    assert core.decide("post", _verify(False), {"verdict": "merge_ok"}, 2, 2)["action"] == "stop"


def test_feedback_text_has_failures_and_findings():
    v = {"rule_ok": False, "rule_message": "1 source file(s) changed but no test file changed",
         "changed_tests": [{"cmd": ["pytest", "t.py"], "code": 1, "tail": "AssertionError boom"}]}
    review = {"verdict": "merge_after_fixes", "last_findings": [
        {"severity": "major", "title": "Missing tenant check", "file": "app/a.py", "line": 10, "evidence": "E", "suggested_fix": "F"}, "junk"]}
    text = core.feedback_text(v, review)
    assert "Unit-test rule" in text and "AssertionError boom" in text
    assert "**[major] Missing tenant check** (app/a.py:10)" in text and "Suggested fix: F" in text
    assert core.feedback_text({}, None) == "(no specific feedback)"
    assert core.feedback_text(v, review, limit=20).endswith("…(cut)")


def test_severity_counts():
    assert core.severity_counts([{"severity": "major"}, {"severity": "nit"}, {"severity": "x"}, "y"]) == "B0 M1 m0 n1"


# --- cost ledger ------------------------------------------------------------------------------------------

from datetime import datetime, timezone  # noqa: E402


def test_cost_row_statuses_and_jst_time():
    state = {"run_id": "r1", "branch": "impl-agent/x", "pr_number": 77, "title": "Fix\n  login"}
    t = datetime(2026, 12, 14, 15, 30, tzinfo=timezone.utc)  # 00:30 JST next day
    ok = core.cost_row(state, "implement", {"finished": True, "is_error": False, "cost_usd": 1.23456, "turns": 4, "duration_s": 90}, "m", t)
    assert ok == {"time_jst": "2026-12-15 00:30", "run_id": "r1", "step": "implement", "status": "ok", "cost_usd": "1.2346",
                  "turns": 4, "duration_s": 90, "model": "m", "branch": "impl-agent/x", "pr": 77, "title": "Fix login"}
    assert core.cost_row(state, "fix_1", {"finished": True, "is_error": True, "cost_usd": 0.5}, "m", t)["status"] == "error"
    killed = core.cost_row({}, "fix_2", {"finished": False, "timed_out": True, "cost_usd": 0.0}, "m", t)
    assert killed["status"] == "timed_out" and killed["cost_usd"] == "" and killed["pr"] == ""
    assert core.cost_row({}, "x", {"finished": False}, "m", t)["status"] == "no_result"


def test_cost_csv_and_day_total():
    t1 = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 14, 20, 0, tzinfo=timezone.utc)  # next JST day
    r1 = core.cost_row({"title": 'a, "quoted"'}, "implement", {"finished": True, "cost_usd": 1.5}, "m", t1)
    r2 = core.cost_row({}, "fix_1", {"finished": True, "cost_usd": 0.25}, "m", t1)
    r3 = core.cost_row({}, "fix_2", {"finished": False}, "m", t1)
    r4 = core.cost_row({}, "implement", {"finished": True, "cost_usd": 9}, "m", t2)
    text = core.cost_csv_line(r1, True) + "".join(core.cost_csv_line(r, False) for r in (r2, r3, r4))
    assert text.splitlines()[0] == ",".join(core.COST_FIELDS)
    assert len(text.splitlines()) == 5
    assert core.day_total(text, "2026-12-14") == 1.75
    assert core.day_total(text, "2026-12-15") == 9.0
    assert core.day_total("", "2026-12-14") == 0.0


def test_conflict_marker_files_finds_added_marker_lines_only():
    diff = "\n".join([
        "diff --git a/app/x.py b/app/x.py", "--- a/app/x.py", "+++ b/app/x.py", "@@ -1 +1,5 @@",
        "+<<<<<<< HEAD", "+a = 1", "+=======", "+a = 2", "+>>>>>>> refs/remotes/origin/staging",
        "diff --git a/docs/md.md b/docs/md.md", "--- a/docs/md.md", "+++ b/docs/md.md", "@@ -1 +1 @@",
        "+Heading", "+=========",   # a setext heading underline is longer than the marker: not a conflict
        "-<<<<<<< HEAD",            # a removed marker line is fine
        "diff --git a/new.txt b/new.txt", "--- /dev/null", "+++ b/new.txt", "+>>>>>>> theirs",
    ])
    assert core.conflict_marker_files(diff) == ["app/x.py", "new.txt"]
    assert core.conflict_marker_files("") == []


def test_reference_branches_reads_named_lines_in_order_without_repeats():
    task = "# T\nReference-Branch: feat/par-01-r1\nbody\nReference-Branch: refs/heads/feat/x\nReference-Branch: feat/par-01-r1\n"
    assert core.reference_branches(task) == ["feat/par-01-r1", "feat/x"]
    assert core.reference_branches("no refs here\nreference-branch: lower") == []


@pytest.mark.parametrize("bad", ["../etc", "-rf", "a..b", "x.lock", "a//b", "trail/", "a;b", "a$(x)"])
def test_reference_branches_refuses_unsafe_names(bad):
    with pytest.raises(ValueError):
        core.reference_branches(f"Reference-Branch: {bad}\n")


def test_reference_branches_caps_the_count():
    with pytest.raises(ValueError):
        core.reference_branches("\n".join(f"Reference-Branch: b{i}" for i in range(4)))


def test_reference_note_names_paths_and_says_build_on_the_base():
    assert core.reference_note([]) == ""
    note = core.reference_note([{"branch": "feat/a", "sha": "a" * 40, "merge_base": "b" * 40, "path": "/work/ws/reference/feat__a"}])
    assert "`/work/ws/reference/feat__a`" in note and "/work/ws/reference/feat__a.diff" in note and "build on the current base" in note
    assert core.reference_dir_name("feat/par-01-r1") == "feat__par-01-r1"

def test_failed_subtests_are_listed_too():
    out = ("SUBFAILED(file=\"'jobs.py'\", line='585') tests/test_r.py::RetentionTests::test_logs - AssertionError: x\n"
           "SUBFAILED[two words] tests/test_s.py::test_z - assert 1\n"
           "SUBFAILED [other form] (i=1) tests/test_s.py::test_z\n3 failed, 41 passed in 2s")
    want = ["tests/test_r.py::RetentionTests::test_logs", "tests/test_s.py::test_z"]
    assert core.failed_tests(out) == want
    assert core.all_failures(out) == want


def test_a_failure_that_is_counted_but_not_named_is_never_lost():
    out = "FAILED tests/test_a.py::test_x - x\nSOMETHING tests/test_b.py::test_y\n2 failed, 3 passed, 1 error in 1s"
    assert core.all_failures(out) == ["tests/test_a.py::test_x", f"1 {core.UNLISTED}"]
    assert core.all_failures("5 passed in 1s") == []
    assert core.new_failures(core.all_failures(out), ["tests/test_a.py"]) == [f"1 {core.UNLISTED}"]


# --- full suite once, then related tests ---------------------------------------------------------------------


def test_all_failures_lists_failed_and_error_lines():
    out = ("FAILED tests/test_a.py::test_x[a b] - assert 1 == 2\nERROR tests/test_b.py - ImportError: x\n"
           "ERROR tests/test_c.py::test_y\nFAILED tests/test_a.py::test_x[a b] - again\nnot FAILED here\n2 failed")
    assert core.all_failures(out) == ["tests/test_a.py::test_x[a b]", "tests/test_b.py", "tests/test_c.py::test_y"]


def test_new_failures_leaves_the_known_files_out():
    got = core.new_failures(["tests/test_known.py::t1", "tests/test_known.py", "tests/test_new.py::t2"], ["tests/test_known.py"])
    assert got == ["tests/test_new.py::t2"]


def test_related_tests_finds_imports_file_names_and_harnesses():
    files = {
        "tests/test_parts.py": "from app.db import parts, store\n",
        "tests/test_word.py": "x = 'spare parts'\n",
        "tests/test_path.py": "P = 'app/db/parts.py'\n",
        "tests/ui.cjs": "read('ai_plans.js')\n",
        "tests/test_ui.py": "run('tests/ui.cjs')\n",
        "tests/test_other.py": "import app.other\n",
    }
    got, broad = core.related_tests(["app/db/parts.py", "app/web/static/ui/ai_plans.js"], files, 10)
    assert got == ["tests/test_parts.py", "tests/test_path.py", "tests/test_ui.py"] and broad == []


def test_related_tests_reports_a_file_that_everything_imports():
    files = {f"tests/test_{i}.py": "from app.config import settings\n" for i in range(5)}
    assert core.related_tests(["app/config.py"], files, 4) == ([], ["app/config.py"])


def test_new_failures_block_the_review_and_reach_the_fix_prompt():
    v = {"rule_ok": True, "changed_tests": [{"code": 0, "cmd": ["x"]}],
         "full_suite": {"code": 1, "pass_line": "3 failed, 9 passed", "new_failures": ["tests/test_n.py::t"], "tail": "boom"}}
    assert core.verify_ok(v) is False
    assert core.decide("pre", v, None, 0, 3)["action"] == "fix"
    text = core.feedback_text(v, None)
    assert "New failures in the full suite" in text and "tests/test_n.py::t" in text and "boom" in text
    v["full_suite"]["new_failures"] = []     # only the known files fail
    assert core.verify_ok(v) is True and core.decide("pre", v, None, 0, 3)["action"] == "review"
    v["related_tests"] = {"code": 1, "new_failures": ["tests/test_r.py::t"]}
    assert core.verify_ok(v) is False and "related to your last change" in core.feedback_text(v, None)


def test_pr_body_says_the_full_suite_was_not_repeated():
    v = {"rule_ok": True, "changed_tests": [], "related_tests": {"code": 0, "pass_line": "40 passed", "files": 7, "new_failures": []},
         "full_suite_earlier": {"code": 1, "pass_line": "69 failed, 24000 passed", "new_failures": []}}
    body = core.pr_body({"summary": "s", "done": True}, v, {"task": "t"}, "footer")
    assert "✅ 7 test files related to this change: 40 passed" in body
    assert "not repeated after them: 69 failed, 24000 passed (only files that also fail on the base branch here)" in body


def test_stack_branch_takes_one_own_branch():
    assert core.stack_branch("# T\nbody", "impl-agent/") is None
    assert core.stack_branch("# T\nStack-On: refs/heads/impl-agent/x\nStack-On: impl-agent/x\n", "impl-agent/") == "impl-agent/x"
    with pytest.raises(ValueError, match="at most one"):
        core.stack_branch("Stack-On: impl-agent/x\nStack-On: impl-agent/y\n", "impl-agent/")


def test_pr_body_names_the_pr_to_merge_first():
    pr = {"summary": "S", "title": "T", "test_result": ""}
    state = {"run_id": "r", "task": "t", "stack_on": {"branch": "impl-agent/x", "sha": "a" * 40}}
    body = core.pr_body(pr, {"rule_ok": True}, state, "footer")
    assert body.startswith("> **Stacked on `impl-agent/x`: merge that PR first.**") and "## Summary" in body
    assert "Stacked on" not in core.pr_body(pr, {"rule_ok": True}, {"run_id": "r", "task": "t"}, "footer")


def test_split_files_keeps_every_file_once_and_balances():
    sizes = {f"tests/test_{i}.py": (i + 1) * 100 for i in range(11)}
    parts = core.split_files(sizes, 4)
    assert len(parts) == 4 and sorted(f for p in parts for f in p) == sorted(sizes)
    totals = [sum(sizes[f] for f in p) for p in parts]
    assert max(totals) - min(totals) <= max(sizes.values())
    assert core.split_files({"a": 0}, 3) == [["a"]] and core.split_files({}, 3) == []


def test_sum_pass_lines():
    text = core.sum_pass_lines(["2 failed, 10 passed, 1 warning in 3.5s", "5 passed, 2 warnings, 1 error, 4 subtests passed in 100.25s (0:01:40)"])
    assert text == "2 failed, 15 passed, 3 warnings, 1 errors, 4 subtests passed in 103.8s (2 parts)"
    assert core.sum_pass_lines(["3 passed in 1.0s", ""]).endswith("(2 parts, 1 without a result)")


def test_tracker_marks_a_call_the_api_refused():
    def summary(*events):
        t = core.StreamTracker()
        for e in events:
            t.feed(json.dumps(e))
        return t.summary()

    refused = summary({"type": "result", "is_error": True, "api_error_status": 429, "result": "API Error: Request rejected (429)"})
    assert refused["refused"] is True and refused["api_error_status"] == 429
    # an older CLI without api_error_status: the text says it
    assert summary({"type": "result", "is_error": True, "result": "API Error: 500 Internal server error"})["refused"] is True
    # Claude's own end (budget, turns) and a normal end are not refusals; no result at all is not one either
    assert summary({"type": "result", "is_error": True, "subtype": "error_max_turns", "result": "stopped"})["refused"] is False
    assert summary({"type": "result", "is_error": False, "result": "ok"})["refused"] is False
    assert summary()["refused"] is False
