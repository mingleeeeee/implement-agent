"""Phase tests with a real local git remote and fake `gh` / `claude` programs on PATH (no network, no secrets)."""
import csv
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from agent import core, main

FAKE_GH = r'''#!/bin/bash
echo "$*" >> "{log}"
case "$1 $2" in
  "issue view") echo '{{"number": 12, "title": "Add CSV export", "body": "Export the audit log.", "url": "https://github.com/o/r/issues/12"}}' ;;
  "pr create") echo "https://github.com/o/r/pull/77" ;;
  "pr view") cat "{pr_view}" ;;
  "pr ready") exit "$(cat "{ready_code}" 2>/dev/null || echo 0)" ;;
  *) exit 0 ;;
esac
'''

# Fake claude: records its argv and prompt, edits the repo as the scenario file says, writes pr.json, streams events.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys, pathlib
d = pathlib.Path("{dir}")
(d / "claude_argv.json").write_text(json.dumps(sys.argv[1:]))
(d / "claude_prompt.txt").write_text(sys.stdin.read())
(d / "claude_env.json").write_text(json.dumps(sorted(os.environ)))
sc = json.loads((d / "scenario.json").read_text())
for path, text in sc.get("files", {{}}).items():
    p = pathlib.Path(path); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
if "pr" in sc:
    pathlib.Path("{run}/pr.json").write_text(json.dumps(sc["pr"]))
todos = [{{"content": "Implement", "status": "completed"}}, {{"content": "Test", "activeForm": "Testing", "status": "in_progress"}}]
print(json.dumps({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "TodoWrite", "input": {{"todos": todos}}}}]}}}}))
print(json.dumps(sc.get("result") or {{"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 1.5, "num_turns": 7, "duration_ms": 60000, "result": "ok"}}))
'''


def sh(*cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture
def env(tmp_path, monkeypatch):
    ws, run, review, fake, led = tmp_path / "ws", tmp_path / "run", tmp_path / "review", tmp_path / "fake", tmp_path / "ledger"
    for d in (ws, run, review, fake, led):
        d.mkdir()
    # remote with a staging branch
    origin = tmp_path / "origin.git"
    sh("git", "init", "-q", "--bare", str(origin))
    seed = tmp_path / "seed"
    sh("git", "init", "-q", "-b", "staging", str(seed))
    (seed / "app").mkdir()
    (seed / "app" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (seed / "tests").mkdir()
    (seed / "tests" / "test_calc.py").write_text("from app.calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    (seed / "app" / "__init__.py").write_text("")
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed"], ["push", "-q", str(origin), "staging"]):
        sh("git", *c, cwd=seed)
    sh("git", "push", "-q", str(origin), "staging:refs/heads/impl-agent/20261214-add-csv-export", cwd=seed)

    gh_log = tmp_path / "gh.log"
    make_exec(fake / "gh", FAKE_GH.format(log=gh_log, pr_view=tmp_path / "pr_view.json", ready_code=tmp_path / "ready_code"))
    make_exec(fake / "claude", FAKE_CLAUDE.format(dir=tmp_path, run=run))
    monkeypatch.setenv("PATH", f"{fake}:{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_value")
    monkeypatch.setenv("AGENT_ANTHROPIC_API_KEY", "sk-ant-agent")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/x")
    main.set_root(ws, run, review, led)
    posts = []
    monkeypatch.setattr(main, "notify", lambda state, title, body="", facts=(): posts.append("\n".join([title, body, *facts])))

    cfg = main.load_config()
    cfg["clone_url"] = str(origin)
    cfg["implement"]["setup_command"] = "true"
    cfg["verify"]["full_suite_command"] = "python -m pytest -q -p no:cacheprovider tests"
    cfg["verify"]["full_suite_parts"] = 1     # the parts have their own tests
    cfg["slack"]["progress_min_interval_seconds"] = 0

    class E:
        pass

    e = E()
    e.__dict__.update(tmp=tmp_path, ws=ws, run=run, review=review, ledger=led, origin=origin, gh_log=gh_log, posts=posts, cfg=cfg)
    e.scenario = lambda **kw: (tmp_path / "scenario.json").write_text(json.dumps(kw))
    e.gh_calls = lambda: gh_log.read_text().splitlines() if gh_log.exists() else []
    e.state = lambda: json.loads((run / "state.json").read_text())
    return e


def request(e, **kw):
    (e.run / "request.json").write_text(json.dumps({"run_id": "20261214-101500", **kw}))


GOOD_CODE = {"app/calc.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
             "tests/test_sub.py": "from app.calc import sub\n\ndef test_sub():\n    assert sub(3, 1) == 2\n"}
PR = {"title": "Add sub()", "summary": "Adds sub.\n\nMore.", "tests": ["tests/test_sub.py"], "test_result": "1 passed", "done": True}


def through_publish(e, files=GOOD_CODE, pr=PR):
    request(e, task="Add a sub function", base="main")
    assert main.phase_setup(e.cfg) == 0
    e.scenario(files=files, pr=pr)
    assert main.phase_implement(e.cfg) == 0
    assert main.phase_verify(e.cfg) == 0
    assert main.phase_publish(e.cfg) == 0


# --- setup ------------------------------------------------------------------------------------------------


def test_setup_creates_own_branch_from_staging(env):
    request(env, task="# Add CSV export\nplease", base="main")
    assert main.phase_setup(env.cfg) == 0
    s = env.state()
    assert s["base"] == "staging" and s["title"] == "Add CSV export"
    # impl-agent/20261214-add-csv-export already exists on the remote, so the next free name is used
    assert s["branch"] == "impl-agent/20261214-add-csv-export-2"
    repo = env.ws / "repo"
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=repo) == s["branch"]
    assert sh("git", "rev-parse", "HEAD", cwd=repo) == s["base_sha"] == sh("git", "--git-dir", str(env.origin), "rev-parse", "staging")
    assert "ghp_secret_value" not in (repo / ".git" / "config").read_text()
    assert "Started" in env.posts[0]


def test_setup_copies_reference_branches_outside_the_repo(env):
    seed = env.tmp / "seed"
    sh("git", "checkout", "-q", "-b", "feat/old-try", cwd=seed)
    (seed / "app" / "ledger.py").write_text("LEDGER = 1\n")
    sh("git", "add", "-A", cwd=seed)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old ledger try", cwd=seed)
    sh("git", "push", "-q", str(env.origin), "feat/old-try", cwd=seed)
    request(env, task="# Redo the ledger\nReference-Branch: feat/old-try\nport it", base="main")
    assert main.phase_setup(env.cfg) == 0
    s = env.state()
    ref = s["references"][0]
    assert ref["branch"] == "feat/old-try" and ref["sha"] == sh("git", "--git-dir", str(env.origin), "rev-parse", "feat/old-try")
    assert ref["merge_base"] == s["base_sha"]
    root = env.ws / "reference"
    assert (root / "feat__old-try" / "app" / "ledger.py").read_text() == "LEDGER = 1\n"
    assert "old ledger try" in (root / "feat__old-try.log").read_text()
    assert "+LEDGER = 1" in (root / "feat__old-try.diff").read_text()
    assert str(root / "feat__old-try") in s["task"] and "build on the current base" in s["task"]
    repo = env.ws / "repo"
    assert not (repo / "app" / "ledger.py").exists() and sh("git", "status", "--porcelain", cwd=repo) == ""
    assert "Reference:" in env.posts[0] and "feat/old-try" in env.posts[0]
    assert "*Task:* task text from -Task or -TaskFile" in env.posts[0] and "command line" not in env.posts[0]


def test_setup_refuses_a_bad_reference_name_before_cloning(env, monkeypatch):
    request(env, task="# T\nReference-Branch: ../../etc", base="main")
    monkeypatch.setattr(main, "load_config", lambda: env.cfg)
    assert main.main(["x", "setup"]) == 1
    assert "bad Reference-Branch" in env.posts[-1] and not (env.ws / "repo").exists()


def _push_other_pr(env, branch):
    seed = env.tmp / "seed"
    sh("git", "checkout", "-q", "-b", branch, cwd=seed)
    (seed / "app" / "rules.py").write_text("RULES = 1\n")
    sh("git", "add", "-A", cwd=seed)
    sh("git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "rule format", cwd=seed)
    sh("git", "push", "-q", str(env.origin), branch, cwd=seed)
    return sh("git", "--git-dir", str(env.origin), "rev-parse", branch)


def test_setup_stacks_a_run_on_another_open_pr(env):
    other = env.cfg["branch_prefix"] + "20261216-rules"
    sha = _push_other_pr(env, other)
    request(env, task=f"# Second card\nStack-On: {other}\nuse the rules", base="main")
    assert main.phase_setup(env.cfg) == 0
    s, repo = env.state(), env.ws / "repo"
    assert s["base_sha"] == sha and s["stack_on"] == {"branch": other, "sha": sha} and s["base"] == "staging"
    assert s["branch"] != other and sh("git", "rev-parse", "HEAD", cwd=repo) == sha
    assert (repo / "app" / "rules.py").read_text() == "RULES = 1\n"
    assert "starts from another open PR" in s["task"] and other in s["task"]
    assert f"*Stacked on:* `{other}`" in env.posts[0]
    assert main.changed_files(s["base_sha"]) == []   # the other PR's files are not this run's changes


def test_setup_without_stack_on_still_starts_from_the_base_branch(env):
    _push_other_pr(env, env.cfg["branch_prefix"] + "20261216-rules")
    request(env, task="# Second card\nno stack", base="main")
    assert main.phase_setup(env.cfg) == 0
    s = env.state()
    assert "stack_on" not in s and s["base_sha"] == sh("git", "--git-dir", str(env.origin), "rev-parse", "staging")
    assert "Stacked on" not in env.posts[0] and not (env.ws / "repo" / "app" / "rules.py").exists()


@pytest.mark.parametrize("name", ["staging", "main", "feat/someone-else", "impl-agent/../main"])
def test_setup_stacks_only_on_the_agents_own_branches(env, monkeypatch, name):
    request(env, task=f"# T\nStack-On: {name}", base="main")
    monkeypatch.setattr(main, "load_config", lambda: env.cfg)
    assert main.main(["x", "setup"]) == 1
    assert "bad Stack-On" in env.posts[-1] and not (env.ws / "repo").exists()


def test_setup_reads_the_task_from_an_issue(env):
    request(env, issue=12, task="Only the API part")
    assert main.phase_setup(env.cfg) == 0
    s = env.state()
    assert s["issue_url"] == "https://github.com/o/r/issues/12"
    assert s["task"].startswith("Add CSV export") and s["task"].endswith("Extra instructions:\nOnly the API part")
    assert env.gh_calls()[0].startswith("issue view 12 --repo your-org/your-repo")
    assert "*Task:* https://github.com/o/r/issues/12" in env.posts[0]


def test_setup_without_task_fails_and_main_reports(env, monkeypatch):
    request(env)
    monkeypatch.setattr(main, "load_config", lambda: env.cfg)
    assert main.main(["x", "setup"]) == 1
    assert "no task" in env.posts[-1] and env.state()["errors"][0]["phase"] == "setup"


def test_setup_needs_a_token(env, monkeypatch):
    request(env, task="x")
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(RuntimeError, match="GITHUB_TOKEN"):
        main.phase_setup(env.cfg)


# --- implement --------------------------------------------------------------------------------------------


def test_implement_runs_claude_with_only_the_agent_key(env):
    request(env, task="Add a sub function")
    main.phase_setup(env.cfg)
    env.scenario(files=GOOD_CODE, pr=PR)
    assert main.phase_implement(env.cfg) == 0
    s = env.state()
    assert s["implement"]["cost_usd"] == 1.5 and s["cost_usd"] == 1.5 and s["implement"]["is_error"] is False
    argv = json.loads((env.tmp / "claude_argv.json").read_text())
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5" and "--max-budget-usd" in argv
    assert "WebFetch" in argv[argv.index("--disallowedTools"):]
    names = json.loads((env.tmp / "claude_env.json").read_text())
    assert "ANTHROPIC_API_KEY" in names
    assert not {"GITHUB_TOKEN", "GH_TOKEN", "SLACK_WEBHOOK_URL", "AGENT_ANTHROPIC_API_KEY"} & set(names)
    prompt = (env.tmp / "claude_prompt.txt").read_text()
    assert "Add a sub function" in prompt and "Unit tests are mandatory" in prompt and s["branch"] in prompt
    assert any("Implement progress" in p and "Testing" in p for p in env.posts)
    assert any("Claude finished" in p for p in env.posts)


def test_implement_without_key_fails_early(env, monkeypatch):
    request(env, task="x")
    main.phase_setup(env.cfg)
    monkeypatch.delenv("AGENT_ANTHROPIC_API_KEY")
    with pytest.raises(RuntimeError, match="AGENT_ANTHROPIC_API_KEY"):
        main.phase_implement(env.cfg)
    assert not (env.tmp / "claude_argv.json").exists()


def test_stream_claude_kills_at_timeout(env, tmp_path):
    (env.ws / "repo").mkdir()
    code, timed_out = main.stream_claude(["sleep", "30"], "", main.plain_env(), 1, lambda l: None, tmp_path / "log")
    assert timed_out and code != 0


# --- verify -----------------------------------------------------------------------------------------------


def test_verify_passes_with_tests(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    env.scenario(files=GOOD_CODE, pr=PR)
    main.phase_implement(env.cfg)
    assert main.phase_verify(env.cfg) == 0
    v = json.loads((env.run / "verify.json").read_text())
    assert v["source"] == ["app/calc.py"] and v["tests"] == ["tests/test_sub.py"]
    assert v["ok"] is True and v["changed_tests"][0]["pass_line"].startswith("1 passed")
    assert v["full_suite"]["code"] == 0 and v["full_suite"]["pass_line"].startswith("2 passed")


def test_verify_fails_source_without_tests(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    env.scenario(files={"app/calc.py": "def add(a, b):\n    return a + b + 0\n"}, pr=PR)
    main.phase_implement(env.cfg)
    main.phase_verify(env.cfg)
    v = json.loads((env.run / "verify.json").read_text())
    assert v["rule_ok"] is False and v["ok"] is False and "no test file changed" in v["rule_message"]


def test_verify_fails_on_a_failing_test(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    env.scenario(files={**GOOD_CODE, "tests/test_sub.py": "def test_sub():\n    assert False\n"}, pr=PR)
    main.phase_implement(env.cfg)
    main.phase_verify(env.cfg)
    v = json.loads((env.run / "verify.json").read_text())
    assert v["ok"] is False and v["changed_tests"][0]["code"] == 1 and v["changed_tests"][0]["failed"] == ["tests/test_sub.py::test_sub"]


def test_verify_with_no_changes_is_not_ok(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    main.phase_verify(env.cfg)
    v = json.loads((env.run / "verify.json").read_text())
    assert v["ok"] is False and v["rule_message"] == "nothing changed"


# --- publish ----------------------------------------------------------------------------------------------


def test_publish_commits_pushes_and_opens_a_normal_pr(env):
    through_publish(env)
    s = env.state()
    assert s["pr_number"] == 77 and s["draft"] is False
    remote_head = sh("git", "--git-dir", str(env.origin), "rev-parse", f"refs/heads/{s['branch']}")
    assert remote_head == s["head_sha"]
    msg = sh("git", "--git-dir", str(env.origin), "log", "-1", "--format=%an%n%B", s["branch"])
    assert msg.startswith("implement-agent\nAdd sub()\n\nAdds sub.") and msg.rstrip().endswith("Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")
    # staging itself is untouched
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", "staging") == s["base_sha"]
    create = [c for c in env.gh_calls() if c.startswith("pr create")][0]
    # the user asked for normal PRs (2026-12-14): never --draft
    assert "--base staging" in create and f"--head {s['branch']}" in create and "--draft" not in create
    body = (env.run / "pr_body.md").read_text()
    assert "1 passed" in body and "draft" not in body.lower() and "never merges" in body
    assert "PR #" in env.posts[-1] and " opened" in env.posts[-1] and "the local review agent checks it next" in env.posts[-1]


def _work_until_verify(env):
    request(env, task="Add a sub function", base="main")
    assert main.phase_setup(env.cfg) == 0
    env.scenario(files=GOOD_CODE, pr=PR)
    assert main.phase_implement(env.cfg) == 0 and main.phase_verify(env.cfg) == 0


def test_publish_takes_another_name_when_a_parallel_run_pushed_the_same_branch(env):
    _work_until_verify(env)
    name = env.state()["branch"]
    _push_other_pr(env, name)     # the other run was set up at the same time and published first
    theirs = sh("git", "--git-dir", str(env.origin), "rev-parse", f"refs/heads/{name}")
    assert main.phase_publish(env.cfg) == 0
    s = env.state()
    assert s["branch"] == name + "-2" and s["pr_number"] == 77
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", f"refs/heads/{name}") == theirs   # never overwritten
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", f"refs/heads/{s['branch']}") == s["head_sha"]
    assert f"--head {s['branch']}" in [c for c in env.gh_calls() if c.startswith("pr create")][0]


def test_publish_keeps_its_own_branch_when_an_earlier_publish_stopped_halfway(env):
    through_publish(env)
    s = env.state()
    name = s["branch"]
    s.pop("pr_number")            # pushed, then opening the PR failed
    main.save_state(s)
    assert main.phase_publish(env.cfg) == 0
    assert env.state()["branch"] == name


def test_publish_opens_a_normal_pr_even_when_tests_fail(env):
    through_publish(env, files={"app/calc.py": "x = 1\n"})
    assert env.state()["draft"] is False
    assert "--draft" not in [c for c in env.gh_calls() if c.startswith("pr create")][0]


def test_publish_updates_the_existing_pr_on_a_fix_round(env):
    through_publish(env)
    first = env.state()["head_sha"]
    env.scenario(files={"tests/test_sub.py": "from app.calc import sub\n\ndef test_sub():\n    assert sub(5, 1) == 4\n"}, pr=PR)
    assert main.phase_fix(env.cfg) == 0
    main.phase_verify(env.cfg)
    assert main.phase_publish(env.cfg) == 0
    s = env.state()
    assert s["round"] == 1 and s["head_sha"] != first
    calls = env.gh_calls()
    assert sum(c.startswith("pr create") for c in calls) == 1
    assert any(c.startswith("pr edit 77") for c in calls)
    assert not any(c.startswith(("pr ready", "pr merge")) for c in calls)
    assert s["draft"] is False
    log = sh("git", "--git-dir", str(env.origin), "log", "--format=%s", s["branch"]).splitlines()
    assert log[0] == "Fix review round 1: Add sub()" and log[1] == "Add sub()"


def test_publish_with_no_changes_opens_nothing(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    assert main.phase_publish(env.cfg) == 0
    assert env.state()["phase"] == "no_changes" and env.gh_calls() == []


def test_publish_refuses_a_protected_branch(env):
    through_publish(env)
    s = env.state()
    s["branch"] = "staging"
    main.save_state(s)
    with pytest.raises(Exception, match="staging"):
        main.phase_publish(env.cfg)


# --- GitHub failures while publishing ---------------------------------------------------------------------

GRAPHQL = "GraphQL: Something went wrong while executing your query on 2026-12-15T11:42:09Z."


def flaky(monkeypatch, match, errors, act_first=False):
    """The commands whose argv contains all of match fail with these errors, one each, then work."""
    real, left, waits = main.run, list(errors), []
    nap = main.time.sleep   # subprocess.wait sleeps for milliseconds through the same function: those stay real
    monkeypatch.setattr(main.time, "sleep", lambda s: waits.append(s) if s >= 1 else nap(s))

    def run(cmd, **kw):
        if all(m in cmd for m in match) and left:
            if act_first:
                real(cmd, **kw)
            return subprocess.CompletedProcess(cmd, 1, "", left.pop(0))
        return real(cmd, **kw)
    monkeypatch.setattr(main, "run", run)
    return waits


@pytest.mark.parametrize("match", [("gh", "edit"), ("git", "push")])
def test_publish_tries_again_after_a_short_github_failure(env, monkeypatch, match):
    through_publish(env)
    waits = flaky(monkeypatch, match, [GRAPHQL, "HTTP 502: Bad Gateway"])
    (env.ws / "repo" / "app" / "calc.py").write_text("def add(a, b):\n    return b + a\n")
    assert main.phase_publish(env.cfg) == 0
    s = env.state()
    assert waits == [10, 30] and s["phase"] == "published"
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", s["branch"]) == s["head_sha"]


def test_publish_gives_up_on_a_long_outage_and_at_once_on_a_real_error(env, monkeypatch):
    through_publish(env)
    waits = flaky(monkeypatch, ("gh", "edit"), [GRAPHQL] * 4)
    with pytest.raises(RuntimeError, match="gh pr edit failed"):
        main.phase_publish(env.cfg)
    assert waits == [10, 30, 90]
    waits = flaky(monkeypatch, ("gh", "edit"), ["HTTP 403: Resource not accessible by personal access token"])
    with pytest.raises(RuntimeError, match="403"):
        main.phase_publish(env.cfg)
    assert waits == []


@pytest.mark.parametrize("opened", [True, False])
def test_a_failed_pr_create_never_opens_a_second_pr(env, monkeypatch, opened):
    request(env, task="Add a sub function", base="main")
    main.phase_setup(env.cfg)
    env.scenario(files=GOOD_CODE, pr=PR)
    main.phase_implement(env.cfg)
    main.phase_verify(env.cfg)
    flaky(monkeypatch, ("gh", "create"), ["HTTP 504: Gateway Timeout"], act_first=opened)
    outer, url = main.run, "https://github.com/your-org/your-repo/pull/12"
    monkeypatch.setattr(main, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, url + "\n" if opened else "", "")
                        if cmd[:3] == ["gh", "pr", "list"] else outer(cmd, **kw))
    assert main.phase_publish(env.cfg) == 0
    assert len([c for c in env.gh_calls() if "pr create" in c]) == 1
    if opened:
        assert env.state()["pr_number"] == 12


# --- gate -------------------------------------------------------------------------------------------------


def gate(env, stage, monkeypatch):
    monkeypatch.setenv("GATE_STAGE", stage)
    assert main.phase_gate(env.cfg) == 0
    return json.loads((env.run / "decision.json").read_text())


def ledger(env, verdict, sha, findings=()):
    (env.review / "ledger.json").write_text(json.dumps({"prs": {"77": {"verdict": verdict, "last_reviewed_sha": sha, "last_findings": list(findings)}}}))


def test_gate_pre_asks_for_review_when_tests_pass(env, monkeypatch):
    through_publish(env)
    d = gate(env, "pre", monkeypatch)
    assert d["action"] == "review" and d["pr_number"] == 77 and d["head_sha"] == env.state()["head_sha"]


def test_gate_pre_fixes_failing_tests(env, monkeypatch):
    through_publish(env, files={"app/calc.py": "x = 1\n"})
    assert gate(env, "pre", monkeypatch)["action"] == "fix"


MINOR = [{"severity": "minor", "title": "Rows can be cut off", "file": "app/calc.py", "line": 5},
         {"severity": "nit", "title": "Global flag", "file": "app/calc.py", "line": 1}]


@pytest.mark.parametrize("on,action", [(True, "fix"), (False, "ready")])
def test_gate_post_fixes_findings_left_on_a_pass_by_config(env, monkeypatch, on, action):
    assert main.load_config()["review"]["fix_all_findings"] is True  # the shipped config fixes every finding
    env.cfg["review"]["fix_all_findings"] = on
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"], MINOR)
    assert gate(env, "post", monkeypatch)["action"] == action


def test_ready_reports_findings_left_after_the_last_round(env, monkeypatch):
    through_publish(env)
    s = env.state()
    s["round"] = env.cfg["review"]["max_fix_rounds"]
    main.save_state(s)
    ledger(env, "merge_ok", s["head_sha"], MINOR)
    view = {"state": "OPEN", "isDraft": False, "baseRefName": "staging", "headRefName": s["branch"], "headRefOid": s["head_sha"]}
    (env.tmp / "pr_view.json").write_text(json.dumps(view))
    assert gate(env, "post", monkeypatch)["action"] == "ready"
    assert main.phase_ready(env.cfg) == 0
    assert "2 finding(s) left after 3 fix round(s)" in env.posts[-1]


def continue_in_a_fresh_workspace(env, monkeypatch):
    """A finished run whose workspace is gone: -Continue sets up again on the PR branch."""
    fresh = env.tmp / "ws2"
    fresh.mkdir()
    main.set_root(fresh, env.run, env.review, env.ledger)
    monkeypatch.setenv("IMPL_CONTINUE", "1")
    return fresh


def test_continue_checks_out_the_pr_branch_at_the_reviewed_head(env, monkeypatch):
    through_publish(env)
    before = env.state()
    ledger(env, "merge_ok", before["head_sha"], MINOR)
    continue_in_a_fresh_workspace(env, monkeypatch)
    real_git, calls = main.git, []
    monkeypatch.setattr(main, "git", lambda *a, **kw: calls.append((a[0], (kw.get("env") or {}).get("GITHUB_TOKEN"))) or real_git(*a, **kw))
    assert main.phase_setup(env.cfg) == 0
    # the clone is partial on GitHub: clone, fetch and checkout (which downloads the PR's files) all need the token
    # (run 20261214-050717 failed with "Authentication failed ... could not fetch ... from promisor remote")
    assert {c: t for c, t in calls if c in ("clone", "fetch", "checkout")} == {"clone": "ghp_secret_value", "fetch": "ghp_secret_value",
                                                                              "checkout": "ghp_secret_value"}
    monkeypatch.setattr(main, "git", real_git)
    s = env.state()
    assert s["phase"] == "continue_setup_done"
    assert {k: s[k] for k in ("pr_number", "branch", "head_sha", "base_sha", "task", "round")} == \
           {k: before[k] for k in ("pr_number", "branch", "head_sha", "base_sha", "task", "round")}
    assert main.git("rev-parse", "HEAD") == before["head_sha"]
    assert main.git("rev-parse", "--abbrev-ref", "HEAD") == before["branch"]
    assert "Continuing" in env.posts[-1] and "pull/77" in env.posts[-1]
    # the loop goes on: gate(post) asks for a fix of the findings, and the fix lands on the same PR
    assert gate(env, "post", monkeypatch)["action"] == "fix"
    env.scenario(files={"app/calc.py": GOOD_CODE["app/calc.py"] + "\n# fixed\n"}, pr=PR)
    assert main.phase_fix(env.cfg) == 0
    assert "Rows can be cut off" in (env.tmp / "claude_prompt.txt").read_text()
    assert main.phase_verify(env.cfg) == 0
    assert main.phase_publish(env.cfg) == 0
    s = env.state()
    remote = sh("git", "--git-dir", str(env.origin), "log", "--format=%s", s["branch"]).splitlines()
    assert remote[0] == "Fix review round 1: Add sub()" and remote[1] == "Add sub()"  # on top, never forced
    calls = env.gh_calls()
    assert sum(c.startswith("pr create") for c in calls) == 1 and any(c.startswith("pr edit 77") for c in calls)


def test_continue_refuses_when_someone_pushed_after_the_review(env, monkeypatch, tmp_path):
    through_publish(env)
    s = env.state()
    other = tmp_path / "other"
    sh("git", "clone", "-q", "--branch", s["branch"], str(env.origin), str(other))
    (other / "x.txt").write_text("x")
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "human"], ["push", "-q", "origin", s["branch"]]):
        sh("git", *c, cwd=other)
    continue_in_a_fresh_workspace(env, monkeypatch)
    with pytest.raises(RuntimeError, match="someone pushed"):
        main.phase_setup(env.cfg)


def test_continue_refuses_a_run_without_a_pr(env, monkeypatch):
    request(env, task="Add a sub function")
    main.save_state({"run_id": "20261214-101500", "repo": "your-org/your-repo", "base": "staging", "phase": "local_done"})
    continue_in_a_fresh_workspace(env, monkeypatch)
    with pytest.raises(RuntimeError, match="no PR to continue"):
        main.phase_setup(env.cfg)


def test_gate_post_passes_only_the_reviewed_head(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"])
    assert gate(env, "post", monkeypatch)["action"] == "ready"
    assert json.loads((env.run / "review.json").read_text())["verdict"] == "merge_ok"
    ledger(env, "merge_ok", "0" * 40)
    d = gate(env, "post", monkeypatch)
    assert d["action"] == "stop" and "did not review this head" in d["reason"]
    assert "Stopped: left for a person" in env.posts[-1]


def test_gate_peek_tells_the_next_step_and_changes_nothing(env, monkeypatch):
    """The runner asks while the full suite waits for its turn: only peek.json is written."""
    (env.run / "state.json").write_text(json.dumps({"pr_number": 77, "head_sha": "abc", "round": 0, "task": "t"}))
    (env.run / "pr.json").write_text(json.dumps(PR))
    (env.run / "verify.json").write_text(json.dumps({"rule_ok": True, "changed_tests": [], "full_suite_pending": True}))
    said = []
    monkeypatch.setattr(main, "notify", lambda *a, **k: said.append(a))
    monkeypatch.setenv("GATE_STAGE", "peek")
    before = (env.run / "state.json").read_text()
    for verdict, sha, action in (("merge_after_fixes", "abc", "fix"), ("merge_ok", "abc", "stop"), ("merge_after_fixes", "old", "stop")):
        ledger(env, verdict, sha)
        assert main.phase_gate(env.cfg) == 0
        assert json.loads((env.run / "peek.json").read_text())["action"] == action
    assert (env.run / "state.json").read_text() == before and said == []
    assert not (env.run / "decision.json").exists() and not (env.run / "review.json").exists()


def test_gate_post_fix_then_stop_after_max_rounds(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_after_fixes", env.state()["head_sha"], [{"severity": "major", "title": "T"}])
    assert gate(env, "post", monkeypatch)["action"] == "fix"
    s = env.state()
    s["round"] = env.cfg["review"]["max_fix_rounds"]
    main.save_state(s)
    assert gate(env, "post", monkeypatch)["action"] == "stop"


def test_gate_stops_when_the_agent_did_not_finish(env, monkeypatch):
    through_publish(env, pr={**PR, "done": False})
    assert gate(env, "pre", monkeypatch)["action"] == "stop"


def test_fix_prompt_carries_the_review_findings(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_after_fixes", env.state()["head_sha"],
           [{"severity": "major", "title": "Missing tenant check", "file": "app/calc.py", "line": 2}])
    gate(env, "post", monkeypatch)
    env.scenario(files={}, pr=PR)
    main.phase_fix(env.cfg)
    prompt = (env.tmp / "claude_prompt.txt").read_text()
    assert "fix round 1 of 3" in prompt and "Missing tenant check" in prompt and "pull/77" in prompt
    assert env.state()["cost_usd"] == 3.0


def test_fix_sent_back_by_failing_tests_keeps_the_findings_of_a_review_of_this_head(env, monkeypatch):
    # A crashed fix round left the tests failing, gate(pre) sent it back to fix, and the
    # second round saw only the failing check, not the two review findings still open on the same head.
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"], MINOR)
    assert gate(env, "post", monkeypatch)["action"] == "fix"
    (env.run / "verify.json").write_text(json.dumps({"ok": False, "rule_ok": True, "changed_tests": [
        {"cmd": ["pytest", "tests/test_sub.py"], "code": 1, "tail": "No module named pytest"}]}))
    assert gate(env, "pre", monkeypatch)["action"] == "fix"
    env.scenario(files={}, pr=PR)
    assert main.phase_fix(env.cfg) == 0
    prompt = (env.tmp / "claude_prompt.txt").read_text()
    assert "No module named pytest" in prompt and "Rows can be cut off" in prompt and "Global flag" in prompt


def test_fix_drops_the_findings_of_a_review_of_an_older_head(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"], MINOR)
    gate(env, "post", monkeypatch)
    s = env.state()
    s["head_sha"] = "1" * 40   # a fix was pushed since that review: it is reviewed again before its findings count
    main.save_state(s)
    gate(env, "pre", monkeypatch)
    env.scenario(files={}, pr=PR)
    main.phase_fix(env.cfg)
    assert "Rows can be cut off" not in (env.tmp / "claude_prompt.txt").read_text()


# --- dependency install --------------------------------------------------------------------------------------


def counted_setup(env, script: str) -> Path:
    """A setup command that runs `script` with $N = how many times it ran (1, 2, ...)."""
    n = env.tmp / "setup_count"
    env.cfg["implement"]["setup_command"] = f'N=$(( $(cat {n} 2>/dev/null || echo 0) + 1 )); echo $N > {n}; {script}'
    return n


def test_install_retries_a_timeout_and_rebuilds_a_half_built_venv(env):
    # Run 20261214-073753: pip ran past 1200 s, the TimeoutExpired crashed the fix round, and the next round found a
    # venv with python but no packages, which the old check (bin/python exists) took as installed.
    through_publish(env)
    shutil.rmtree(main.VENV, ignore_errors=True)
    (main.VENV / "bin").mkdir(parents=True)
    (main.VENV / "bin" / "python").write_text("half built")
    env.cfg["implement"]["setup_timeout_seconds"] = 1
    n = counted_setup(env, f'if [ $N = 1 ]; then sleep 5; fi; mkdir -p {main.VENV}/bin; echo full > {main.VENV}/bin/pip')
    assert main.ensure_venv(env.cfg, env.state()) is True
    assert n.read_text().strip() == "2"
    assert not (main.VENV / "bin" / "python").exists() and (main.VENV / "bin" / "pip").read_text().strip() == "full"
    assert main.ensure_venv(env.cfg, env.state()) is True and n.read_text().strip() == "2"   # installed once only


def test_install_that_fails_twice_is_posted_and_the_fix_round_still_runs(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"], MINOR)
    gate(env, "post", monkeypatch)
    shutil.rmtree(main.VENV, ignore_errors=True)
    n = counted_setup(env, "echo pypi is down >&2; exit 7")
    env.scenario(files={}, pr=PR)
    assert main.phase_fix(env.cfg) == 0
    assert n.read_text().strip() == "2"
    assert any("Dependency install failed twice" in p and "Exit 7" in p and "pypi is down" in p for p in env.posts)
    assert env.state()["round"] == 1 and not (main.VENV / main.VENV_READY).exists()


# --- ready (implement-agent never merges) ------------------------------------------------------------------


def passed_review(env, monkeypatch, **pr_view):
    through_publish(env)
    s = env.state()
    ledger(env, "merge_ok", s["head_sha"])
    gate(env, "post", monkeypatch)
    view = {"state": "OPEN", "isDraft": True, "baseRefName": "staging", "headRefName": s["branch"], "headRefOid": s["head_sha"], **pr_view}
    (env.tmp / "pr_view.json").write_text(json.dumps(view))
    return s


def test_gate_post_passing_review_means_ready_not_merge(env, monkeypatch):
    passed_review(env, monkeypatch)
    d = json.loads((env.run / "decision.json").read_text())
    assert d["action"] == "ready"


def test_ready_takes_an_older_draft_pr_out_of_draft_and_never_merges(env, monkeypatch):
    s = passed_review(env, monkeypatch)  # isDraft=True: a PR an older version opened as a draft
    assert not any(c.startswith("pr ready") for c in env.gh_calls())
    assert main.phase_ready(env.cfg) == 0
    calls = env.gh_calls()
    assert [c for c in calls if c.startswith("pr ready")] == ["pr ready 77 --repo your-org/your-repo"]
    assert not any(c.startswith("pr merge") for c in calls)
    st = env.state()
    assert st["phase"] == "ready_for_human" and st["draft"] is False
    assert "A person merges it" in env.posts[-1] and "never merges" in env.posts[-1] and s["head_sha"][:10] in env.posts[-1]
    # staging itself is untouched by the whole run
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", "staging") == st["base_sha"]


def test_ready_on_a_normal_pr_only_reports_the_pass(env, monkeypatch):
    passed_review(env, monkeypatch, isDraft=False)
    assert main.phase_ready(env.cfg) == 0
    assert not any(c.startswith(("pr ready", "pr merge")) for c in env.gh_calls())
    assert env.state()["phase"] == "ready_for_human"


def test_ready_failure_is_reported(env, monkeypatch):
    passed_review(env, monkeypatch)
    (env.tmp / "ready_code").write_text("1")
    assert main.phase_ready(env.cfg) == 0
    assert env.state()["phase"] == "ready_failed" and "Could not mark" in env.posts[-1]


@pytest.mark.parametrize("change,reason", [({"headRefOid": "f" * 40}, "pushed after the review"),
                                           ({"baseRefName": "main"}, "base is main"),
                                           ({"headRefName": "other"}, "head branch changed"),
                                           ({"state": "CLOSED"}, "state CLOSED")])
def test_ready_refuses_when_the_pr_changed(env, monkeypatch, change, reason):
    passed_review(env, monkeypatch, **change)
    assert main.phase_ready(env.cfg) == 0
    assert not any(c.startswith(("pr merge", "pr ready")) for c in env.gh_calls())
    assert env.state()["phase"] == "ready_refused" and reason in env.posts[-1]


def test_ready_refuses_without_a_passing_review(env, monkeypatch):
    through_publish(env)
    gate(env, "pre", monkeypatch)
    with pytest.raises(RuntimeError, match="ready refused"):
        main.phase_ready(env.cfg)
    assert not any(c.startswith("pr ready") for c in env.gh_calls())


def test_there_is_no_merge_code_path():
    assert "merge" not in main.PHASES
    src = (Path(main.__file__)).read_text(encoding="utf-8")
    assert '"pr", "merge"' not in src and "gh pr merge" not in src


# --- costs ------------------------------------------------------------------------------------------------


def test_every_claude_run_is_a_row_in_costs_csv(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_after_fixes", env.state()["head_sha"], [{"severity": "minor", "title": "T"}])
    gate(env, "post", monkeypatch)
    env.scenario(files={}, pr=PR)
    main.phase_fix(env.cfg)
    rows = list(csv.DictReader((env.ledger / "costs.csv").open(encoding="utf-8")))
    assert [r["step"] for r in rows] == ["implement", "fix_1"]
    assert all(r["cost_usd"] == "1.5000" and r["status"] == "ok" and r["turns"] == "7" for r in rows)
    assert rows[0]["run_id"] == "20261214-101500" and rows[0]["model"] == "claude-opus-5-5"
    assert rows[0]["pr"] == "" and rows[1]["pr"] == "77" and rows[1]["branch"].startswith("impl-agent/")
    assert (env.ledger / "costs.csv").read_text(encoding="utf-8").count("time_jst") == 1  # one header
    assert [c["step"] for c in env.state()["costs"]] == ["implement", "fix_1"]
    finished = [p for p in env.posts if "Claude finished" in p]
    assert "*$1.50* this step\n$1.50 this run\n$1.50 today" in finished[0] and "*$1.50* this step\n$3.00 this run\n$3.00 today" in finished[1]


def test_a_run_without_a_result_records_no_guessed_cost(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    make_exec(env.tmp / "fake" / "claude", "#!/bin/bash\ncat >/dev/null\nexit 1\n")
    main.phase_implement(env.cfg)
    row = list(csv.DictReader((env.ledger / "costs.csv").open(encoding="utf-8")))[0]
    assert row["status"] == "no_result" and row["cost_usd"] == ""
    assert any("cost not reported" in p for p in env.posts)


def test_an_unwritable_ledger_never_fails_the_run(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    env.ledger.rmdir()
    env.ledger.write_text("not a dir")
    env.scenario(files=GOOD_CODE, pr=PR)
    assert main.phase_implement(env.cfg) == 0
    assert env.state()["costs"][0]["cost_usd"] == "1.5000"


def test_main_usage():
    assert main.main(["x"]) == 2
    assert main.main(["x", "nope"]) == 2


# --- local mode (no GitHub) and -Resume --------------------------------------------------------------------


@pytest.fixture
def local(env, monkeypatch):
    """Local mode: no GitHub token in the environment, staging comes from a bundle like the one the PC makes."""
    seed = env.tmp / "pc-checkout"
    sh("git", "clone", "-q", str(env.origin), str(seed))          # has refs/remotes/origin/staging, like the PC
    bundle = env.tmp / "src" / "staging.bundle"
    bundle.parent.mkdir()
    sh("git", "bundle", "create", "-q", str(bundle), "refs/remotes/origin/staging", cwd=seed)
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setenv("IMPL_LOCAL", "1")
    monkeypatch.setenv("IMPL_SOURCE_BUNDLE", str(bundle))
    make_exec(env.tmp / "fake" / "gh", "#!/bin/bash\necho \"$*\" >> \"%s\"\nexit 9\n" % env.gh_log)
    return env


def through_commit(e, files=GOOD_CODE, pr=PR):
    request(e, task="Add a sub function")
    assert main.phase_setup(e.cfg) == 0
    e.scenario(files=files, pr=pr)
    assert main.phase_implement(e.cfg) == 0
    assert main.phase_verify(e.cfg) == 0
    return main.phase_commit(e.cfg)


def test_local_setup_clones_staging_from_the_bundle_without_a_token(local):
    request(local, task="# Add CSV export\nplease")
    assert main.phase_setup(local.cfg) == 0
    s, repo = local.state(), local.ws / "repo"
    assert s["local"] is True and s["base_sha"] == sh("git", "--git-dir", str(local.origin), "rev-parse", "staging")
    # nothing on GitHub is asked, so the name is not bumped past the branch that exists there
    assert s["branch"] == "impl-agent/20261214-add-csv-export"
    assert sh("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=repo) == s["branch"]
    assert sh("git", "rev-parse", "HEAD", cwd=repo) == s["base_sha"]
    assert sh("git", "for-each-ref", "--format=%(refname)", cwd=repo).splitlines() == [
        f"refs/heads/{s['branch']}", "refs/remotes/origin/staging"]          # no leftover bundle refs
    assert sh("git", "remote", "get-url", "origin", cwd=repo) == str(local.origin)   # GitHub URL for -Resume
    assert local.gh_calls() == [] and "local mode" in local.posts[0]


def test_local_setup_also_takes_a_bundle_of_a_plain_staging_branch(local, monkeypatch):
    bundle = local.tmp / "src" / "heads.bundle"
    sh("git", "--git-dir", str(local.origin), "bundle", "create", "-q", str(bundle), "staging")
    monkeypatch.setenv("IMPL_SOURCE_BUNDLE", str(bundle))
    request(local, task="x")
    assert main.phase_setup(local.cfg) == 0
    assert local.state()["base_sha"] == sh("git", "--git-dir", str(local.origin), "rev-parse", "staging")


@pytest.mark.parametrize("problem", ["missing", "no_staging"])
def test_local_setup_fails_clearly_without_a_usable_bundle(local, monkeypatch, problem):
    if problem == "missing":
        monkeypatch.setenv("IMPL_SOURCE_BUNDLE", str(local.tmp / "nope.bundle"))
        want = "source bundle not found"
    else:
        other = local.tmp / "src" / "other.bundle"
        sh("git", "--git-dir", str(local.origin), "bundle", "create", "-q", str(other), "impl-agent/20261214-add-csv-export")
        monkeypatch.setenv("IMPL_SOURCE_BUNDLE", str(other))
        want = "no `staging` branch"
    request(local, task="x")
    with pytest.raises(RuntimeError, match=want):
        main.phase_setup(local.cfg)


def test_local_mode_refuses_an_issue(local):
    request(local, issue=12)
    with pytest.raises(RuntimeError, match="cannot read a GitHub issue"):
        main.phase_setup(local.cfg)
    assert local.gh_calls() == []


def test_local_commit_commits_on_the_branch_and_pushes_nothing(local):
    assert through_commit(local) == 0
    s, repo = local.state(), local.ws / "repo"
    assert s["phase"] == "local_done" and s["tests_ok"] is True and s["done"] is True
    assert sh("git", "rev-parse", "HEAD", cwd=repo) == s["head_sha"] != s["base_sha"]
    assert sh("git", "log", "-1", "--format=%an|%s", cwd=repo) == "implement-agent|Add sub()"
    assert sh("git", "status", "--porcelain", cwd=repo) == ""
    # nothing reached the remote and gh was never called
    assert sh("git", "--git-dir", str(local.origin), "for-each-ref", "--format=%(refname)").splitlines() == [
        "refs/heads/impl-agent/20261214-add-csv-export", "refs/heads/staging"]
    assert local.gh_calls() == []
    # the run folder holds the commit: a bundle that applies on staging, a patch and the PR body
    check = local.tmp / "check"
    sh("git", "clone", "-q", str(local.origin), str(check))
    sh("git", "fetch", "-q", str(local.run / "result.bundle"), f"{s['branch']}:refs/heads/from-bundle", cwd=check)
    assert sh("git", "rev-parse", "from-bundle", cwd=check) == s["head_sha"]
    assert "def sub(a, b)" in (local.run / "result.patch").read_text(encoding="utf-8")
    assert "## Tests" in (local.run / "pr_body.md").read_text(encoding="utf-8")
    assert "NOT pushed" in local.posts[-1] and "-Resume 20261214-101500" in local.posts[-1]


def test_local_fix_rounds_end_in_one_plain_commit(local):
    request(local, task="Add a sub function")
    main.phase_setup(local.cfg)
    local.scenario(files={"app/calc.py": GOOD_CODE["app/calc.py"], "tests/test_sub.py": "def test_sub():\n    assert False\n"}, pr=PR)
    main.phase_implement(local.cfg)
    main.phase_verify(local.cfg)
    local.scenario(files=GOOD_CODE, pr=PR)
    main.phase_fix(local.cfg)
    main.phase_verify(local.cfg)
    assert main.phase_commit(local.cfg) == 0
    repo = local.ws / "repo"
    assert sh("git", "log", "--format=%s", f"{local.state()['base_sha']}..HEAD", cwd=repo).splitlines() == ["Add sub()"]


def test_local_commit_reports_unfinished_work(local):
    assert through_commit(local, files={"app/calc.py": "x = 1\n"}, pr={**PR, "done": False}) == 0
    s = local.state()
    assert s["phase"] == "local_done" and s["tests_ok"] is False and s["done"] is False
    assert "Not finished: the agent said it could not finish; tests still fail" in local.posts[-1]


def test_local_commit_with_no_changes(local):
    assert through_commit(local, files={}) == 0
    assert local.state()["phase"] == "no_changes" and not (local.run / "result.bundle").exists()


def test_resume_publishes_the_local_commit_as_a_normal_pr(local, monkeypatch):
    assert through_commit(local) == 0
    head = local.state()["head_sha"]
    monkeypatch.delenv("IMPL_LOCAL")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_value")
    make_exec(local.tmp / "fake" / "gh", FAKE_GH.format(log=local.gh_log, pr_view=local.tmp / "pr_view.json", ready_code=local.tmp / "ready_code"))
    assert main.phase_publish(local.cfg) == 0
    s = local.state()
    assert s["pr_number"] == 77 and s["head_sha"] == head and s["draft"] is False
    assert sh("git", "--git-dir", str(local.origin), "rev-parse", f"refs/heads/{s['branch']}") == head
    assert any(c.startswith("pr create") and "--draft" not in c and "--base staging" in c for c in local.gh_calls())


# --- follow-up (-Continue <run> -TaskFile …): new work on the same PR -------------------------------------------


def push_to_staging(env, path, text, msg="staging moved"):
    other = env.tmp / f"stg-{len(list(env.tmp.glob('stg-*')))}"
    sh("git", "clone", "-q", "--branch", "staging", str(env.origin), str(other))
    p = other / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg], ["push", "-q", "origin", "staging"]):
        sh("git", *c, cwd=other)
    return sh("git", "rev-parse", "HEAD", cwd=other)


def followup_in_a_fresh_workspace(env, monkeypatch, task="Add the hook tests"):
    continue_in_a_fresh_workspace(env, monkeypatch)
    monkeypatch.setenv("IMPL_FOLLOWUP", "1")
    if task is not None:
        (env.run / "followup.json").write_text(json.dumps({"task": task}))


def test_followup_merges_staging_and_lands_on_the_same_pr(env, monkeypatch):
    through_publish(env)
    before = env.state()
    s = dict(before, round=2)   # earlier fix rounds are kept in the history, the follow-up starts at round 0
    main.save_state(s)
    ledger(env, "merge_ok", before["head_sha"], MINOR)
    new_staging = push_to_staging(env, "docs/notes.md", "staging moved on\n")
    followup_in_a_fresh_workspace(env, monkeypatch)
    assert main.phase_setup(env.cfg) == 0
    s = env.state()
    assert s["phase"] == "followup_setup_done" and s["followup"] == "Add the hook tests"
    assert s["base_sha"] == new_staging and s["round"] == 0 and s["merge_conflicts"] == []
    assert s["followups"][-1]["rounds_before"] == 2 and s["followups"][-1]["from_head"] == before["head_sha"]
    assert len(main.git("rev-list", "--parents", "-n", "1", "HEAD").split()) == 3   # a merge commit, staging is in
    assert main.git("rev-parse", "--abbrev-ref", "HEAD") == before["branch"]
    assert "Follow-up on" in env.posts[-1] and "merged cleanly" in env.posts[-1]
    env.scenario(files={"tests/test_hooks.py": "def test_hooks():\n    assert True\n"}, pr=dict(PR, title="Add sub() and hook tests"))
    assert main.phase_implement(env.cfg) == 0
    prompt = (env.tmp / "claude_prompt.txt").read_text()
    assert "Add the hook tests" in prompt and "Add a sub function" in prompt and "none (the merge was clean)" in prompt
    assert env.state()["followup_runs"][-1]["cost_usd"] == 1.5
    rows = list(csv.DictReader((env.ledger / "costs.csv").open(encoding="utf-8")))
    assert rows[-1]["step"] == "followup_1"
    assert main.phase_verify(env.cfg) == 0
    v = json.loads((env.run / "verify.json").read_text())
    changed = [c for c in v["changed"] if "__pycache__" not in c]   # the seed repo has no .gitignore
    assert changed == ["app/calc.py", "tests/test_hooks.py", "tests/test_sub.py"]   # the PR against the new staging only
    assert v["ok"]
    assert main.phase_publish(env.cfg) == 0
    s = env.state()
    remote = sh("git", "--git-dir", str(env.origin), "log", "--first-parent", "--format=%s", s["branch"]).splitlines()
    assert remote[0] == "Follow-up: Add sub() and hook tests" and remote[2] == "Add sub()"   # on top, never forced
    calls = env.gh_calls()
    assert sum(c.startswith("pr create") for c in calls) == 1 and any(c.startswith("pr edit 77") for c in calls)
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", "staging") == new_staging   # staging untouched
    assert gate(env, "pre", monkeypatch)["action"] == "review"


def test_followup_leaves_merge_conflicts_for_claude_and_the_commit_ends_the_merge(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"])
    push_to_staging(env, "app/calc.py", "def add(a, b):\n    return b + a\n")
    followup_in_a_fresh_workspace(env, monkeypatch)
    assert main.phase_setup(env.cfg) == 0
    s = env.state()
    assert s["merge_conflicts"] == ["app/calc.py"] and "1 file(s) in conflict" in env.posts[-1]
    assert "<<<<<<<" in (main.REPO / "app/calc.py").read_text()
    resolved = "def add(a, b):\n    return b + a\n\n\ndef sub(a, b):\n    return a - b\n"
    env.scenario(files={"app/calc.py": resolved}, pr=PR)
    assert main.phase_implement(env.cfg) == 0
    assert "- `app/calc.py`" in (env.tmp / "claude_prompt.txt").read_text()
    assert main.phase_verify(env.cfg) == 0
    assert main.phase_publish(env.cfg) == 0
    head = env.state()["head_sha"]
    assert len(main.git("rev-list", "--parents", "-n", "1", head).split()) == 3   # the follow-up commit is the merge
    assert main.git("log", "-1", "--format=%s", head) == "Follow-up: Add sub()"
    assert sh("git", "--git-dir", str(env.origin), "show", f"{head}:app/calc.py") == resolved.strip()


def test_publish_refuses_conflict_markers_left_in_a_file(env, monkeypatch):
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"])
    push_to_staging(env, "app/calc.py", "def add(a, b):\n    return b + a\n")
    followup_in_a_fresh_workspace(env, monkeypatch)
    assert main.phase_setup(env.cfg) == 0
    env.scenario(files={}, pr=PR)   # Claude did not resolve anything
    assert main.phase_implement(env.cfg) == 0
    head = sh("git", "--git-dir", str(env.origin), "rev-parse", env.state()["branch"])
    with pytest.raises(RuntimeError, match="conflict markers left in app/calc.py"):
        main.phase_publish(env.cfg)
    assert sh("git", "--git-dir", str(env.origin), "rev-parse", env.state()["branch"]) == head   # nothing pushed


def test_followup_without_a_task_is_refused(env, monkeypatch):
    through_publish(env)
    followup_in_a_fresh_workspace(env, monkeypatch, task=None)
    with pytest.raises(RuntimeError, match="no task in followup.json"):
        main.phase_setup(env.cfg)


def test_followup_still_refuses_when_someone_pushed_after_the_review(env, monkeypatch, tmp_path):
    through_publish(env)
    s = env.state()
    other = tmp_path / "other"
    sh("git", "clone", "-q", "--branch", s["branch"], str(env.origin), str(other))
    (other / "x.txt").write_text("x")
    for c in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "human"], ["push", "-q", "origin", s["branch"]]):
        sh("git", *c, cwd=other)
    followup_in_a_fresh_workspace(env, monkeypatch)
    with pytest.raises(RuntimeError, match="someone pushed"):
        main.phase_setup(env.cfg)


def test_followup_merge_and_blob_prefetch_use_the_token(env, monkeypatch):
    """The clone is partial on GitHub: the merge downloads blobs and needs the token (run 20261214-073753 follow-up
    failed: "could not read Username ... could not fetch ... from promisor remote"). Claude's container has no token, so
    setup also reads the PR's diff against the base once, with the token, to download its blobs."""
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"])
    push_to_staging(env, "docs/notes.md", "staging moved on\n")
    followup_in_a_fresh_workspace(env, monkeypatch)
    real_run, real_git, runs, gits = main.run, main.git, [], []
    monkeypatch.setattr(main, "run", lambda cmd, **kw: runs.append((cmd, (kw.get("env") or {}).get("GITHUB_TOKEN"))) or real_run(cmd, **kw))
    monkeypatch.setattr(main, "git", lambda *a, **kw: gits.append((a, (kw.get("env") or {}).get("GITHUB_TOKEN"))) or real_git(*a, **kw))
    assert main.phase_setup(env.cfg) == 0
    merge = [(c, t) for c, t in runs if "merge" in c and "--no-edit" in c]
    assert len(merge) == 1
    cmd, token = merge[0]
    assert token == "ghp_secret_value" and f"credential.helper={main.GIT_CRED}" in cmd
    assert any(a[0] == "diff" and a[-1] == "refs/remotes/origin/staging...HEAD" and t == "ghp_secret_value" for a, t in gits)


def test_cost_rows_from_parallel_runs_never_interleave(tmp_path):
    """Runs going at the same time append to one costs.csv: every row must stay whole."""
    import threading as th
    path = tmp_path / "costs.csv"
    rows = [f"2026-12-15 10:00,run-{i:03d},implement,ok,{i}.0000,1,1,m,b,,{'x' * 300}\n" for i in range(200)]
    workers = [th.Thread(target=lambda chunk=rows[k::4]: [main.append_line(path, r) for r in chunk]) for k in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    got = path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert sorted(got) == sorted(rows)


def test_append_line_creates_the_file_and_keeps_utf8(tmp_path):
    path = tmp_path / "ledger" / "costs.csv"
    path.parent.mkdir()
    main.append_line(path, "time,run\n")
    main.append_line(path, "2026-12-15 10:00,部品\n")
    assert path.read_text(encoding="utf-8") == "time,run\n2026-12-15 10:00,部品\n"


# --- full suite once, then related tests ---------------------------------------------------------------------


def _verify(env):
    main.phase_verify(env.cfg)
    return json.loads((env.run / "verify.json").read_text())


def _implemented(env, extra=None):
    request(env, task="x")
    main.phase_setup(env.cfg)
    env.scenario(files={**GOOD_CODE, **(extra or {})}, pr=PR)
    main.phase_implement(env.cfg)


def test_full_suite_runs_once_then_only_related_tests(env):
    env.cfg["verify"].update(related_tests_args=[], always_tests=["tests/test_missing.py"])
    _implemented(env)
    first = _verify(env)
    assert first["full_suite"]["new_failures"] == [] and "related_tests" not in first
    second = _verify(env)     # what a fix round does: the same workspace, verified again
    assert "full_suite" not in second and second["ok"] is True
    assert second["full_suite_earlier"]["pass_line"].startswith("2 passed")
    assert "tests/test_sub.py" in second["related_tests"]["cmd"] and "tests/test_missing.py" not in second["related_tests"]["cmd"]


def test_full_suite_can_be_repeated_after_fixes(env):
    env.cfg["verify"]["full_suite_after_fix"] = True
    _implemented(env)
    _verify(env)
    assert "full_suite" in _verify(env)


def test_a_new_failure_in_the_full_suite_is_not_ok_and_is_tested_again_after_the_fix(env):
    env.cfg["verify"].update(related_tests_args=[], always_tests=[])
    _implemented(env)
    bad = main.REPO / "tests" / "test_elsewhere.py"
    bad.write_text("def test_e():\n    assert False\n")
    main.git("add", "-A")
    main.git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x")
    main_state = env.state()
    main_state["base_sha"] = main.git("rev-parse", "HEAD").strip()     # the failing file is not one of the changed files
    (env.run / "state.json").write_text(json.dumps(main_state))
    (main.REPO / "tests" / "test_sub.py").write_text("from app.calc import add\n\ndef test_sub():\n    assert add(1, 1) == 2\n")
    v = _verify(env)
    assert v["changed_tests"][0]["code"] == 0 and v["ok"] is False
    assert v["full_suite"]["new_failures"] == ["tests/test_elsewhere.py::test_e"]
    again = _verify(env)
    assert "tests/test_elsewhere.py" in again["related_tests"]["cmd"] and again["ok"] is False
    bad.write_text("def test_e():\n    assert True\n")
    assert _verify(env)["ok"] is True


def test_known_baseline_failures_are_not_new(env):
    env.cfg["verify"]["baseline_failure_files"] = ["tests/test_known.py"]
    r = main.check_new_failures({"all_failed": ["tests/test_known.py::t"]}, env.cfg["verify"])
    assert r["new_failures"] == [] and "retry_tail" not in r


def test_a_failure_that_passes_alone_is_flaky_not_new(env, monkeypatch):
    again = {"code": 1, "all_failed": ["tests/test_a.py::real"], "tail": "t"}
    monkeypatch.setattr(main, "run_tests", lambda cmd, timeout, fast=False: dict(again))
    r = main.check_new_failures({"all_failed": ["tests/test_a.py::real", "tests/test_a.py::load"]}, env.cfg["verify"])
    assert r["new_failures"] == ["tests/test_a.py::real"] and r["flaky"] == ["tests/test_a.py::load"]


def test_a_failure_without_a_name_stays_a_failure(env, monkeypatch):
    monkeypatch.setattr(main, "run_tests", lambda *a, **k: pytest.fail("nothing to run again"))
    unnamed = f"1 {core.UNLISTED}"
    r = main.check_new_failures({"all_failed": ["tests/test_known.py::t", unnamed]},
                                {**env.cfg["verify"], "baseline_failure_files": ["tests/test_known.py"]})
    assert r["new_failures"] == [unnamed]


def test_prompts_tell_the_agent_not_to_run_the_full_suite():
    for name in ("implement.md", "followup.md", "fix.md"):
        assert "**Do not run the full suite**" in (main.APP / "prompts" / name).read_text(encoding="utf-8")


def test_followup_prompt_renumbers_versions_and_migrations():
    text = (main.APP / "prompts" / "followup.md").read_text(encoding="utf-8")
    assert "one above the number on `{base}` now" in text and "the next free number" in text


FAKE_STORE = """import sqlite3
_MIGRATIONS = ["CREATE TABLE a (id TEXT)", "CREATE TABLE b (id TEXT)"]
ran = []
class Store:
    def __init__(self, path=":memory:"):
        self._conn = sqlite3.connect(path)
        self._migrate()
    def _migrate(self):
        ran.append(1)
        n = self._conn.execute("PRAGMA user_version").fetchone()[0]
        for sql in _MIGRATIONS[n:]:
            self._conn.execute(sql)
        self._conn.execute(f"PRAGMA user_version = {len(_MIGRATIONS)}")
        self._conn.commit()
"""


def _fake_store():
    import types
    from agent import ia_fast_store
    st = types.ModuleType("st")
    exec(FAKE_STORE, st.__dict__)
    ia_fast_store.install(st)
    return st


def _tables(s):
    return [r[0] for r in s._conn.execute("SELECT name FROM sqlite_master ORDER BY name")], s._conn.execute("PRAGMA user_version").fetchone()[0]


def test_fast_store_migrates_once_and_copies_after_that(tmp_path):
    st = _fake_store()
    first = st.Store(str(tmp_path / "1.db"))
    first._conn.execute("INSERT INTO a VALUES ('x')")
    first._conn.commit()
    second, third = st.Store(str(tmp_path / "2.db")), st.Store()
    assert len(st.ran) == 1 and _tables(first) == _tables(second) == _tables(third) == (["a", "b"], 2)
    assert second._conn.execute("SELECT COUNT(*) FROM a").fetchone()[0] == 0     # data never leaks between databases


def test_fast_store_runs_the_real_migrations_for_old_files_and_patched_lists(tmp_path):
    import sqlite3
    st = _fake_store()
    st.Store()
    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE a (id TEXT)")
    old.execute("PRAGMA user_version = 1")
    old.commit()
    old.close()
    assert _tables(st.Store(str(tmp_path / "old.db"))) == (["a", "b"], 2) and len(st.ran) == 2
    st._MIGRATIONS.append("CREATE TABLE c (id TEXT)")
    assert _tables(st.Store()) == (["a", "b", "c"], 3) and len(st.ran) == 3


def test_a_cut_off_full_suite_has_no_result_and_runs_again(env):
    _implemented(env)
    env.cfg["verify"].update(full_suite_command="sleep 5", full_suite_timeout_seconds=1)
    v = _verify(env)
    assert v["full_suite"]["code"] == 124 and "full_suite_last" not in env.state()
    assert "did not finish in time" in main.verify_text(v)
    env.cfg["verify"].update(full_suite_command="python -m pytest -q -p no:cacheprovider tests", full_suite_timeout_seconds=60)
    assert _verify(env)["full_suite"]["code"] == 0 and env.state()["full_suite_last"]["code"] == 0


def _parts(env, n=3, **kw):
    env.cfg["verify"].update(full_suite_command="python -m pytest -q -p no:cacheprovider", full_suite_split="tests",
                             full_suite_parts=n, **kw)


def test_the_full_suite_in_parts_runs_every_test_once(env):
    _implemented(env)
    for i in range(5):
        (main.REPO / "tests" / f"test_p{i}.py").write_text(f"def test_p{i}():\n    assert True\n" * (i + 1))
    (main.REPO / "site").mkdir()
    (main.REPO / "site" / "test_s.py").write_text("def test_s():\n    assert True\n")
    whole = main.run_tests(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests", "site"], 60)
    _parts(env, full_suite_whole=["site", "gone"])
    state = {}
    full = main.run_full_suite(env.cfg["verify"], state)
    assert full["code"] == 0 and full["new_failures"] == [] and "(4 parts)" in full["pass_line"]
    assert full["pass_line"].split(" passed")[0] == whole["pass_line"].split(" passed")[0]
    assert state["full_suite_last"]["code"] == 0


def test_a_failure_in_one_part_is_a_failure_of_the_suite(env):
    _implemented(env)
    for i in range(3):
        (main.REPO / "tests" / f"test_p{i}.py").write_text(f"def test_p{i}():\n    assert {i != 1}\n")
    _parts(env)
    full = main.run_full_suite(env.cfg["verify"], {})
    assert full["code"] == 1 and full["new_failures"] == ["tests/test_p1.py::test_p1"] and "1 failed" in full["pass_line"]
    assert "test_p1" in full["tail"]


def test_a_part_without_a_result_is_no_result_for_the_suite(env):
    _implemented(env)
    _parts(env)
    env.cfg["verify"]["full_suite_command"] = "kill -9 $$ #"      # what the memory limit does to a run
    state = {}
    full = main.run_full_suite(env.cfg["verify"], state)
    assert full["code"] == 124 and "without a result" in full["pass_line"] and "full_suite_last" not in state
    _parts(env, full_suite_timeout_seconds=0)
    assert main.run_full_suite(env.cfg["verify"], state)["code"] == 124


def test_only_the_full_and_related_runs_use_the_fast_plugin(env):
    _implemented(env)
    assert "ia_fast_store" in main.fast_env()["PYTEST_ADDOPTS"] and "PYTEST_ADDOPTS" not in main.plain_env()
    v = _verify(env)
    assert v["ok"] is True and v["full_suite"]["code"] == 0


# --- the full suite next to the review (VERIFY_PART) ----------------------------------------------------------


def _quick(env, monkeypatch, files=None):
    env.cfg["verify"].update(related_tests_args=[], always_tests=[])
    _implemented(env, files)
    monkeypatch.setenv("VERIFY_PART", "quick")
    v = _verify(env)
    main.phase_publish(env.cfg)
    return v


def _full(env, monkeypatch):
    monkeypatch.setenv("VERIFY_PART", "full")
    return _verify(env)


def _view(env):
    s = env.state()
    (env.tmp / "pr_view.json").write_text(json.dumps({"state": "OPEN", "isDraft": False, "baseRefName": "staging",
                                                      "headRefName": s["branch"], "headRefOid": s["head_sha"]}))


def test_quick_verify_runs_changed_and_related_tests_and_leaves_the_suite_for_the_review(env, monkeypatch):
    v = _quick(env, monkeypatch)
    assert v["changed_tests"] and v["related_tests"]["new_failures"] == [] and "full_suite" not in v
    assert v["ok"] is True and v["full_suite_pending"] is True and "full_suite_last" not in env.state()
    assert "full suite: running next to the review" in (env.run / "pr_body.md").read_text(encoding="utf-8")
    d = gate(env, "pre", monkeypatch)
    assert d["action"] == "review" and d["full_suite"] is True


def test_a_passing_review_waits_for_the_full_suite(env, monkeypatch):
    _quick(env, monkeypatch)
    ledger(env, "merge_ok", env.state()["head_sha"])
    d = gate(env, "post", monkeypatch)                # the suite has no result
    assert d["action"] == "stop" and "no result" in d["reason"]
    v = _full(env, monkeypatch)
    assert v["full_suite"]["new_failures"] == [] and "full_suite_pending" not in v and v["changed_tests"]
    assert env.state()["full_suite_last"]["code"] == 0
    assert gate(env, "post", monkeypatch)["action"] == "ready"
    _view(env)
    assert main.phase_ready(env.cfg) == 0
    body = (env.run / "pr_body.md").read_text(encoding="utf-8")
    assert "running next to the review" not in body and "full suite (`" in body
    assert any("pr edit" in c for c in env.gh_calls())


def test_a_full_suite_failure_found_next_to_a_passing_review_goes_to_a_fix(env, monkeypatch):
    _quick(env, monkeypatch, {"tests/test_elsewhere.py": "def test_e():\n    assert True\n"})
    (main.REPO / "tests" / "test_elsewhere.py").write_text("def test_e():\n    assert False\n")
    ledger(env, "merge_ok", env.state()["head_sha"])
    assert _full(env, monkeypatch)["ok"] is False
    d = gate(env, "post", monkeypatch)
    assert d["action"] == "fix" and "tests" in d["reason"]
    monkeypatch.setenv("VERIFY_PART", "quick")        # after the fix: related tests, no second full suite
    v = _verify(env)
    assert "tests/test_elsewhere.py" in v["related_tests"]["cmd"] and "full_suite_pending" not in v


def test_tests_stopped_in_the_middle_never_count_as_the_earlier_pass(env, monkeypatch):
    """2026-12-16: Docker stopped during verify; verify.json still held the pass of the round before."""
    assert _quick(env, monkeypatch)["ok"] is True
    earlier = json.loads((env.run / "verify.json").read_text(encoding="utf-8"))
    earlier["full_suite"] = {"code": 1, "new_failures": ["tests/test_x.py::test_x"]}
    (env.run / "verify.json").write_text(json.dumps(earlier), encoding="utf-8")

    def killed(*a, **k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(main, "run_tests", killed)
        with pytest.raises(KeyboardInterrupt):
            main.phase_verify(env.cfg)
    v = json.loads((env.run / "verify.json").read_text(encoding="utf-8"))
    assert v["cut_off"] is True and v["ok"] is False and v["full_suite"]["new_failures"] == ["tests/test_x.py::test_x"]
    ledger(env, "merge_ok", env.state()["head_sha"])
    for stage in ("pre", "post"):
        d = gate(env, stage, monkeypatch)
        assert d["action"] == "stop" and "cut off" in d["reason"]
    assert "cut_off" not in _verify(env)               # a run that finishes has its own result


def test_related_tests_that_ran_out_of_time_are_not_a_pass():
    base = {"rule_ok": True, "changed_tests": [{"code": 0}]}
    assert main.core.verify_ok({**base, "related_tests": {"code": 0, "new_failures": []}}) is True
    assert main.core.verify_ok({**base, "related_tests": {"code": 124, "new_failures": []}}) is False
    assert main.core.verify_ok({**base, "cut_off": True}) is False


def test_a_cut_off_full_suite_next_to_the_review_never_passes(env, monkeypatch):
    _quick(env, monkeypatch)
    monkeypatch.setattr(main, "run_tests", lambda *a, **k: {"cmd": [], "code": 124, "pass_line": "", "failed": [], "tail": "", "all_failed": []})
    v = _full(env, monkeypatch)
    assert v["full_suite_pending"] is True
    ledger(env, "merge_ok", env.state()["head_sha"])
    assert gate(env, "post", monkeypatch)["action"] == "stop"


def test_one_fix_round_after_a_pass(env, monkeypatch):
    assert main.load_config()["review"]["fix_rounds_after_pass"] == 1
    through_publish(env)
    ledger(env, "merge_ok", env.state()["head_sha"], MINOR)
    assert gate(env, "post", monkeypatch)["action"] == "fix"
    assert gate(env, "post", monkeypatch)["action"] == "ready"


def test_the_install_uses_the_packages_of_the_image():
    cmd = main.load_config()["implement"]["setup_command"]
    assert "--system-site-packages" in cmd and "--no-build-isolation" in cmd
    docker = (main.APP / "deploy" / "Dockerfile").read_text(encoding="utf-8") if (main.APP / "deploy").exists() else ""
    reqs = (main.APP / "deploy" / "target-requirements.txt").read_text(encoding="utf-8").splitlines()
    pins = dict(r.split("==") for r in reqs)
    assert f"playwright=={pins['playwright']}" in docker and {"pytest", "pytest-xdist", "setuptools", "fastapi"} <= pins.keys()


# --- a call the API refused (12/17: 429, monthly usage limit) ---------------------------------------------------------

REFUSED = {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429, "total_cost_usd": 0,
           "num_turns": 1, "duration_ms": 300, "result": "API Error: Request rejected (429) · You have reached your API usage limits"}


def test_refused_implement_fails_the_phase_so_nothing_is_tested_or_published(env):
    request(env, task="Add a sub function")
    main.phase_setup(env.cfg)
    env.scenario(files=GOOD_CODE, pr=PR, result=REFUSED)
    assert main.phase_implement(env.cfg) == 1
    s = env.state()
    assert s["phase"] == "implement_refused" and s["implement"]["refused"] is True and s["implement"]["api_error_status"] == 429
    assert any("the API refused the call (429)" in p and "-Resume" in p for p in env.posts)
    # resumed once the API works: implement runs again and ends as usual
    env.scenario(files=GOOD_CODE, pr=PR)
    assert main.phase_implement(env.cfg) == 0 and env.state()["phase"] == "implement_done"


def test_refused_follow_up_fails_the_phase(env):
    request(env, task="x")
    main.phase_setup(env.cfg)
    s = env.state()
    s["followup"] = "also handle CSV"
    main.save_state(s)
    env.scenario(files=GOOD_CODE, pr=PR, result=REFUSED)
    assert main.phase_implement(env.cfg) == 1
    assert env.state()["phase"] == "implement_refused" and env.state()["followup_runs"][-1]["refused"] is True


def test_refused_fix_fails_the_phase_and_keeps_the_round(env):
    through_publish(env)
    env.scenario(files=GOOD_CODE, pr=PR, result=REFUSED)
    assert main.phase_fix(env.cfg) == 1
    s = env.state()
    assert s["round"] == 0 and s["phase"] == "fix_1_refused" and s["fixes"][-1]["refused"] is True
    assert any("Fix round 1: the API refused the call" in p for p in env.posts)
    env.scenario(files=GOOD_CODE, pr=PR)
    assert main.phase_fix(env.cfg) == 0 and env.state()["round"] == 1 and env.state()["phase"] == "fix_1_done"


def test_claude_ending_with_its_own_error_is_not_a_refusal(env):
    # e.g. the budget ran out: Claude worked, its changes are still checked and published
    request(env, task="Add a sub function")
    main.phase_setup(env.cfg)
    env.scenario(files=GOOD_CODE, pr=PR, result={"type": "result", "subtype": "error_max_budget_usd", "is_error": True,
                                                 "total_cost_usd": 25, "num_turns": 90, "duration_ms": 9000, "result": "budget"})
    assert main.phase_implement(env.cfg) == 0
    assert env.state()["phase"] == "implement_done" and env.state()["implement"]["refused"] is False
