"""implement-agent phases. scripts/implement.ps1 runs each in its own container with only the secrets it needs:

    setup      GITHUB_TOKEN, Slack           clone `staging`, create impl-agent/<date>-<slug>
    implement  Anthropic API key, Slack  install deps, `claude -p` implements the task (with unit tests)
    verify     NO secrets, NO network        re-run the changed tests + the full suite (after a fix round: the related tests)
    publish    GITHUB_TOKEN, Slack           commit, push the branch (never force), open/update the PR (not a draft)
    gate       Slack, review ledger (ro)     decide: review / ready / fix / stop  (GATE_STAGE=pre|post|peek)
    fix        Anthropic API key, Slack  `claude -p` fixes failing tests and review findings
    ready      GITHUB_TOKEN, Slack           report the pass (only the head the review agent passed); never merges
    commit     Slack                         local mode only: commit on the branch; write result.bundle/.patch

Local mode (IMPL_LOCAL=1, no GitHub token anywhere): setup clones `staging` from a git bundle the PC made
(IMPL_SOURCE_BUNDLE), and the run ends with `commit` instead of publish. `implement.ps1 -Resume <run>` publishes
it later through the normal publish → gate loop.

Continue mode (IMPL_CONTINUE=1, `implement.ps1 -Continue <run>`): setup checks out the run's own PR branch at the
reviewed head in a fresh workspace; the loop then goes on from gate(post), e.g. to fix findings left on a merge_ok.

Follow-up mode (IMPL_CONTINUE=1 and IMPL_FOLLOWUP=1, `implement.ps1 -Continue <run> -Task/-TaskFile`): new work on the
same PR (for example rules decided after it was opened). Setup checks out the PR branch at the reviewed head and merges
the current `staging` into it (conflicts are left for Claude to resolve); the base becomes that staging head and the fix
rounds start again from 0. Then implement (prompts/followup.md) → verify → publish (the same PR) → gate … as usual.

implement-agent NEVER merges. It opens a normal PR; a passing review (merge_ok on the exact head commit) is
reported, and a person merges it. A PR opened as a draft by an older version is taken out of draft on a pass.

The loop (in implement.ps1): setup → implement → verify → publish → gate(pre) → [review agent] → gate(post)
→ ready, or fix → verify → publish → gate … until ready or out of fix rounds.

/work/ws is a Docker volume for this run (repo/ and venv/); /work/run is this run's folder on the PC;
/work/ledger (implement and fix only) holds costs.csv, one row per Claude run.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from agent import core, slack

APP = Path(__file__).resolve().parent.parent
WS = Path(os.environ.get("IMPL_WS", "/work/ws"))
RUN = Path(os.environ.get("IMPL_RUN", "/work/run"))
REVIEW_STATE = Path(os.environ.get("IMPL_REVIEW_STATE", "/review/state"))
LEDGER = Path(os.environ.get("IMPL_LEDGER", "/work/ledger"))
REPO = WS / "repo"
VENV = WS / "venv"

_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL", "TERM")
GIT_CRED = '!f() { echo username=x-access-token; echo "password=$GITHUB_TOKEN"; }; f'


def set_root(ws: Path, run: Path, review_state: Path | None = None, ledger: Path | None = None) -> None:
    """Point the module at other folders (tests)."""
    global WS, RUN, REPO, VENV, REVIEW_STATE, LEDGER
    WS, RUN = Path(ws), Path(run)
    REPO, VENV = WS / "repo", WS / "venv"
    if review_state is not None:
        REVIEW_STATE = Path(review_state)
    if ledger is not None:
        LEDGER = Path(ledger)


def record_cost(state: dict, step: str, summary: dict, model: str) -> float:
    """Appends this Claude run to costs.csv (and state["costs"]); returns today's total (JST) so far.
    A failure to write the ledger is reported and never fails the run."""
    row = core.cost_row(state, step, summary, model)
    state.setdefault("costs", []).append(row)
    path = LEDGER / "costs.csv"
    try:
        LEDGER.mkdir(parents=True, exist_ok=True)
        append_line(path, core.cost_csv_line(row, header=not path.exists() or path.stat().st_size == 0))
        return core.day_total(path.read_text(encoding="utf-8"), row["time_jst"][:10])
    except OSError as e:
        print(f"cost ledger not written: {type(e).__name__}", file=sys.stderr)
        return float(state.get("cost_usd", 0.0))


# ---------------------------------------------------------------------------
# small I/O helpers
# ---------------------------------------------------------------------------


def append_line(path: Path, text: str) -> None:
    """Appends text with one O_APPEND write, so rows from runs going at the same time never interleave."""
    data = text.encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        while data:
            data = data[os.write(fd, data):]
    finally:
        os.close(fd)



def load_config() -> dict:
    return json.loads((APP / "config.json").read_text(encoding="utf-8"))


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_state() -> dict:
    return read_json(RUN / "state.json", {}) or {}


def save_state(state: dict) -> None:
    write_json(RUN / "state.json", state)


def plain_env(extra: dict | None = None) -> dict:
    """Process basics only, with the venv first on PATH; no secret ever passes through."""
    env = {k: os.environ[k] for k in _KEEP if k in os.environ}
    env["PATH"] = f"{VENV / 'bin'}:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    env["VIRTUAL_ENV"] = str(VENV)
    env.update(extra or {})
    return env


def run(cmd: list[str], *, cwd: Path | None = None, env: dict | None = None, timeout: int = 600,
        input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, input=input_text, text=True,
                          capture_output=True, encoding="utf-8", errors="replace")


# A GitHub or network failure that a second try usually gets past.
_TRANSIENT = re.compile(r"Something went wrong while executing your query|HTTP 50[0234]|50[0234] (?:Bad Gateway|Service|Gateway)"
                        r"|error: 50[0234]|timeout|timed out|connection reset|connection refused|unexpected EOF|early EOF"
                        r"|Could not resolve host|temporarily unavailable", re.I)
RETRY_WAITS = (10, 30, 90)


def run_gh(cmd: list[str], *, env: dict, timeout: int = 180) -> subprocess.CompletedProcess:
    """run() for a GitHub command that may safely run twice: tries again after a transient failure only."""
    for wait in (*RETRY_WAITS, None):
        p = run(cmd, env=env, timeout=timeout)
        if p.returncode == 0 or wait is None or not _TRANSIENT.search(p.stderr or p.stdout or ""):
            return p
        print(f"{' '.join(cmd[:3])}: transient failure, trying again in {wait} s", flush=True)
        time.sleep(wait)
    return p


def git(*args: str, env: dict | None = None, timeout: int = 600, check: bool = True) -> str:
    """git in the clone. A token in env is read by a credential helper and never stored in .git/config."""
    cmd = ["git", "-c", "credential.helper=", "-c", f"credential.helper={GIT_CRED}", *args]
    p = run(cmd, cwd=REPO if REPO.exists() else None, env=env or plain_env(), timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()[-800:]}")
    return p.stdout.strip()


def token_env() -> dict:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GITHUB_TOKEN is not set")
    return plain_env({"GITHUB_TOKEN": token, "GH_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"})


def is_local() -> bool:
    return os.environ.get("IMPL_LOCAL") == "1"


def notify(state: dict, title: str, body: str = "", facts=()) -> None:
    """One Slack card: `title` (plain text, starts with an emoji), `body` (mrkdwn), `facts` (a context line)."""
    slack.post(os.environ.get("SLACK_WEBHOOK_URL"), state, title, body, facts)


def cost_facts(state: dict, step: float | None = None, today: float | None = None) -> list[str]:
    """The cost line of a card, laid out like the review agent's: this step, this run, today."""
    run_cost = float(state.get("cost_usd", 0.0) or 0.0)
    if step is None:
        return [f"💰 *${run_cost:.2f}* this run so far"]
    out = [f"💰 *${step:.2f}* this step", f"${run_cost:.2f} this run"]
    if today is not None:
        out.append(f"${today:.2f} today")
    return out


def tail(text: str, n: int = 4000) -> str:
    text = text or ""
    return text if len(text) <= n else "…" + text[-n:]


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def is_continue() -> bool:
    return os.environ.get("IMPL_CONTINUE") == "1"


def is_followup() -> bool:
    return is_continue() and os.environ.get("IMPL_FOLLOWUP") == "1"


def unmerged_files() -> list[str]:
    return sorted(p for p in git("diff", "--name-only", "--diff-filter=U").splitlines() if p)


def merge_base_branch(cfg: dict, state: dict, env: dict) -> list[str]:
    """Follow-up: merge the current base branch into the PR branch. A clean merge is committed (as the runner's author);
    a conflicting one is left in progress and its files are returned, for Claude to resolve (the publish commit then
    concludes the merge). Never rebases, never touches the base branch."""
    author = cfg["git_author"]
    base_ref = f"refs/remotes/origin/{state['base']}"
    # The clone is partial (blob:none): the merge downloads blobs, so it needs the token (credential helper, as git()).
    p = run(["git", "-c", "credential.helper=", "-c", f"credential.helper={GIT_CRED}", "-c", f"user.name={author['name']}",
             "-c", f"user.email={author['email']}", "merge", "--no-edit", base_ref], cwd=REPO, env=env, timeout=1200)
    files = [] if p.returncode == 0 else unmerged_files()
    if p.returncode != 0 and not files:
        raise RuntimeError(f"git merge of {state['base']} failed: {(p.stderr or p.stdout).strip()[-500:]}")
    # Claude's container has no token: download now the blobs it needs to read the PR's diff against the base.
    git("diff", "--no-color", f"{base_ref}...HEAD", env=env, timeout=1200, check=False)
    return files


def setup_continue(cfg: dict) -> int:
    """`implement.ps1 -Continue <run>`: a fresh workspace on the run's own PR branch, exactly at the head the
    review agent saw, so the loop can go on with more fix rounds. Never touches any other branch.
    With IMPL_FOLLOWUP=1 (a follow-up task in followup.json) it also merges the current base branch (merge_base_branch)."""
    state = load_state()
    if not state.get("pr_number") or not state.get("branch") or not state.get("head_sha"):
        raise RuntimeError("continue: this run has no PR to continue")
    branch, base = state["branch"], state["base"]
    core.check_branch_safe(branch, cfg["branch_prefix"], cfg["protected_branches"])
    env = token_env()
    remote_url = cfg.get("clone_url") or f"https://github.com/{state['repo']}.git"
    git("clone", "--quiet", "--filter=blob:none", "--branch", base, "--single-branch", remote_url, str(REPO), env=env, timeout=1200)
    git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", env=env, timeout=600)
    head = git("rev-parse", f"refs/remotes/origin/{branch}")
    if head != state["head_sha"]:
        raise RuntimeError(f"continue: {branch} is at {head[:10]}, not the reviewed {state['head_sha'][:10]} (someone pushed)")
    # The clone is partial (blob:none): checking out the PR head downloads its files, so it needs the token too.
    git("checkout", "-q", "-b", branch, head, env=env, timeout=1200)
    if not is_followup():
        state.update(phase="continue_setup_done")
        save_state(state)
        notify(state, f":repeat: Continuing PR #{state['pr_number']}",
               f"Fixing the review findings on `{branch}` @ `{head[:10]}`\n{state.get('pr_url')}")
        return 0
    task = ((read_json(RUN / "followup.json", {}) or {}).get("task") or "").strip()
    if not task:
        raise RuntimeError("follow-up: no task in followup.json")
    conflicts = merge_base_branch(cfg, state, env)
    base_sha = git("rev-parse", f"refs/remotes/origin/{state['base']}")
    state.setdefault("followups", []).append({"task": task, "from_head": head, "base_sha": base_sha,
                                              "rounds_before": int(state.get("round", 0)), "merge_conflicts": conflicts})
    state.pop("full_suite_last", None)   # new work on a newer base: its first verify runs the full suite again
    state.update(followup=task, merge_conflicts=conflicts, base_sha=base_sha, round=0, phase="followup_setup_done")
    save_state(state)
    merged = f"{len(conflicts)} file(s) in conflict, left for the agent" if conflicts else "merged cleanly"
    notify(state, f":repeat: Follow-up on PR #{state['pr_number']}",
           f"*Task:* {core.task_title(task)}\n*Branch:* `{branch}` @ `{head[:10]}`\n"
           f"*Base:* `{state['base']}` @ `{base_sha[:10]}`, {merged}\n{state.get('pr_url')}")
    return 0


def phase_setup(cfg: dict) -> int:
    if is_continue():
        return setup_continue(cfg)
    req = read_json(RUN / "request.json", {}) or {}
    repo, base = cfg["target_repo"], cfg["base_branch"]   # the base is fixed by config: always staging
    state = {"run_id": req.get("run_id", "run"), "repo": repo, "base": base, "phase": "setup", "round": 0}
    local = is_local()
    if local:
        state["local"] = True
    env = plain_env() if local else token_env()
    task = (req.get("task") or "").strip()
    if req.get("issue"):
        if local:
            raise RuntimeError("local mode cannot read a GitHub issue: give -Task or -TaskFile")
        p = run(["gh", "issue", "view", str(req["issue"]), "--repo", repo, "--json", "number,title,body,url"], env=env, timeout=120)
        if p.returncode != 0:
            raise RuntimeError(f"gh issue view failed: {p.stderr.strip()[-500:]}")
        issue = json.loads(p.stdout)
        state["issue_url"] = issue.get("url", "")
        task = core.task_from_issue(issue) + (f"\n\nExtra instructions:\n{task}" if task else "")
    if not task:
        raise RuntimeError("no task: give -Task, -TaskFile or -Issue")
    ref_names = core.reference_branches(task)   # a bad name fails here, before anything is cloned
    stack_name = core.stack_branch(task, cfg["branch_prefix"])
    if (ref_names or stack_name) and local:
        raise RuntimeError("local mode cannot fetch Reference-Branch or Stack-On lines: run without -Local")
    state["task"] = task
    state["title"] = core.task_title(task)
    save_state(state)

    remote_url = cfg.get("clone_url") or f"https://github.com/{repo}.git"
    if local:
        start = clone_from_bundle(os.environ.get("IMPL_SOURCE_BUNDLE", ""), base, remote_url)
        existing: set[str] = set()   # nothing is pushed now; a clash shows when -Resume pushes (never forced)
    else:
        git("clone", "--quiet", "--filter=blob:none", "--branch", base, "--single-branch", remote_url, str(REPO), env=env, timeout=1200)
        heads = git("ls-remote", "--heads", "origin", f"refs/heads/{cfg['branch_prefix']}*", env=env)
        existing = {ln.split("refs/heads/", 1)[1] for ln in heads.splitlines() if "refs/heads/" in ln}
        start = "HEAD"
        if stack_name:
            start = f"refs/remotes/origin/{stack_name}"
            git("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{stack_name}:{start}", env=env, timeout=600)
    # With Stack-On this is the other PR's head: "my changes" (tests, commits) are counted from there.
    state["base_sha"] = git("rev-parse", start)
    if stack_name:
        state["stack_on"] = {"branch": stack_name, "sha": state["base_sha"]}
        state["task"] += "\n" + core.stack_note(state["stack_on"], base)
    branch = core.branch_name(cfg["branch_prefix"], state["run_id"], state["title"], existing)
    core.check_branch_safe(branch, cfg["branch_prefix"], cfg["protected_branches"])
    git("checkout", "-q", "-b", branch, state["base_sha"], env=env, timeout=1200)
    if ref_names:
        refs = fetch_references(ref_names, env, state["base_sha"])
        state.update(references=refs, task=state["task"] + "\n" + core.reference_note(refs))
    state.update(branch=branch, phase="setup_done")
    save_state(state)
    src = state.get("issue_url") or "task text from -Task or -TaskFile (its title is in the line above)"
    where = " (local mode: nothing is pushed)" if local else ""
    refs = "".join(f"\n*Reference:* `{x['branch']}` @ `{x['sha'][:10]}`" for x in state.get("references", []))
    if stack_name:
        refs = f"\n*Stacked on:* `{stack_name}`" + refs
    notify(state, ":rocket: Started" + (" (local mode)" if local else ""),
           f"*Repo:* `{repo}`{where}\n*Base:* `{base}` @ `{state['base_sha'][:10]}`\n*Branch:* `{branch}`\n*Task:* {src}{refs}")
    return 0


def fetch_references(names: list[str], env: dict, base_sha: str) -> list[dict]:
    """Copies each reference branch's tree to <workspace>/reference/<name>/ (outside the repository), with its commit
    list and diff since the merge base next to it. Done here because Claude's container has no GitHub token, and the
    clone is partial (blob:none): reading those files later would need one. The branches are only read, never pushed."""
    root = WS / "reference"
    root.mkdir(parents=True, exist_ok=True)
    out = []
    for name in names:
        ref = f"refs/remotes/reference/{name}"
        git("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{name}:{ref}", env=env, timeout=600)
        sha = git("rev-parse", ref)
        mb = git("merge-base", base_sha, sha, env=env, check=False)
        dest = root / core.reference_dir_name(name)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        tar_path = root / f"{dest.name}.tar"
        git("archive", "--format=tar", "-o", str(tar_path), sha, env=env, timeout=1200)
        with tarfile.open(tar_path) as tf:
            tf.extractall(dest, filter="data")
        tar_path.unlink()
        if mb:
            log = git("log", "--no-color", "--format=%h %ad %s", "--date=short", f"{mb}..{sha}", env=env)
            diff = git("diff", "--no-color", mb, sha, env=env, timeout=1200)
            stat = git("diff", "--no-color", "--stat=200", mb, sha, env=env, timeout=1200)
            (root / f"{dest.name}.log").write_text(log + "\n", encoding="utf-8")
            (root / f"{dest.name}.diff").write_text(stat + "\n\n" + diff + "\n", encoding="utf-8")
        out.append({"branch": name, "sha": sha, "merge_base": mb, "path": str(dest)})
    return out


def clone_from_bundle(bundle: str, base: str, remote_url: str) -> str:
    """Local mode: a repo whose origin/<base> comes from the PC's bundle (refs/heads/<base> or
    refs/remotes/origin/<base>); origin points at GitHub for a later -Resume. Returns the ref to start from."""
    if not bundle or not Path(bundle).is_file():
        raise RuntimeError(f"local mode: source bundle not found ({bundle or 'IMPL_SOURCE_BUNDLE is not set'})")
    REPO.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", base)
    git("fetch", "-q", "--no-tags", bundle, "+refs/*:refs/src/*", timeout=1800)
    sha = ""
    for ref in (f"refs/src/heads/{base}", f"refs/src/remotes/origin/{base}"):
        sha = git("rev-parse", "--verify", "--quiet", ref, check=False)
        if sha:
            break
    if not sha:
        raise RuntimeError(f"the source bundle has no `{base}` branch")
    git("update-ref", f"refs/remotes/origin/{base}", sha)
    for ref in git("for-each-ref", "--format=%(refname)", "refs/src").splitlines():
        git("update-ref", "-d", ref)
    git("remote", "add", "origin", remote_url)
    return f"refs/remotes/origin/{base}"


# ---------------------------------------------------------------------------
# implement / fix (Claude)
# ---------------------------------------------------------------------------


def claude_cmd(cfg: dict) -> list[str]:
    imp = cfg["implement"]
    return ["claude", "-p", "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence",
            "--model", imp["model"], "--output-format", "stream-json", "--verbose",
            "--max-turns", str(imp["max_turns"]), "--max-budget-usd", str(imp["max_budget_usd"]),
            "--allowedTools", *imp["allowed_tools"], "--disallowedTools", *imp["disallowed_tools"]]


def claude_env() -> dict:
    key = os.environ.get("AGENT_ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("AGENT_ANTHROPIC_API_KEY is not set")
    return plain_env({"ANTHROPIC_API_KEY": key, "DISABLE_AUTOUPDATER": "1"})


def stream_claude(cmd: list[str], prompt: str, env: dict, timeout: int, on_line, log_path: Path,
                  log_cap: int = 50_000_000) -> tuple[int, bool]:
    """Runs claude, feeding each stdout line to on_line; kills it after `timeout`. Returns (exit code, timed out)."""
    proc = subprocess.Popen(cmd, cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    timed_out = threading.Event()

    def kill():
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, kill)
    timer.start()
    written = 0
    try:
        assert proc.stdin and proc.stdout
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        with log_path.open("a", encoding="utf-8") as log:
            for line in proc.stdout:
                if written < log_cap:
                    log.write(line)
                    written += len(line)
                on_line(line)
        code = proc.wait()
    finally:
        timer.cancel()
    return code, timed_out.is_set()


VENV_READY = ".impl-ready"


def ensure_venv(cfg: dict, state: dict) -> bool:
    """Installs the project's dependencies once per workspace. A marker written only after a clean install tells a
    finished venv from one a timeout or a failure left half built, which is removed and installed again. Tries twice.
    Never raises: a failed install is posted and the phase goes on (Claude has network and can install what is missing)."""
    if (VENV / VENV_READY).exists():
        return True
    timeout = int(cfg["implement"].get("setup_timeout_seconds", 1800))
    out, code = "", 1
    for _ in range(2):
        shutil.rmtree(VENV, ignore_errors=True)
        try:
            p = run(["bash", "-c", cfg["implement"]["setup_command"]], cwd=REPO, env=plain_env(), timeout=timeout)
            out, code = (p.stdout or "") + (p.stderr or ""), p.returncode
        except subprocess.TimeoutExpired:
            out, code = f"timed out after {timeout}s", 124
        (RUN / "setup.log").write_text(out, encoding="utf-8")
        if code == 0:
            VENV.mkdir(parents=True, exist_ok=True)
            (VENV / VENV_READY).write_text("ok\n", encoding="utf-8")
            return True
    notify(state, ":warning: Dependency install failed twice",
           f"Exit {code}; the agent continues and may fix it.\n```{tail(out, 800)}```")
    return False


def run_claude(cfg: dict, state: dict, prompt: str, label: str, step: str) -> dict:
    imp = cfg["implement"]
    tracker = core.StreamTracker()
    interval = cfg["slack"]["progress_min_interval_seconds"]
    last_post = [time.monotonic() - interval]

    def on_line(line: str) -> None:
        tracker.feed(line)
        if tracker.todos_changed and time.monotonic() - last_post[0] >= interval:
            update = tracker.take_todo_update()
            if update:
                notify(state, f":hourglass_flowing_sand: {label} progress", update, [f"🔧 {tracker.tool_calls} tool calls"])
                last_post[0] = time.monotonic()

    notify(state, f":robot_face: {label}: Claude is working", "",
           [f"🧠 `{imp['model']}`", f"💰 budget ${imp['max_budget_usd']}", f"⏱️ limit {imp['timeout_seconds'] // 60} min"])
    code, timed_out = stream_claude(claude_cmd(cfg), prompt, claude_env(), imp["timeout_seconds"], on_line, RUN / "claude.jsonl")
    summary = tracker.summary()
    summary.update(exit_code=code, timed_out=timed_out)
    state["cost_usd"] = round(float(state.get("cost_usd", 0.0)) + summary["cost_usd"], 4)
    today = record_cost(state, step, summary, imp["model"])

    if summary["finished"]:
        facts = cost_facts(state, summary["cost_usd"], today) + [f"🔁 {summary['turns']} turns", f"⏱️ {summary['duration_s'] // 60} min"]
    else:
        facts = ["💰 cost not reported (no final result; check the Anthropic console)", f"${state['cost_usd']:.2f} this run so far"]
    if timed_out:
        notify(state, f":alarm_clock: {label}: Claude was stopped after {imp['timeout_seconds'] // 60} min",
               "Its changes are still checked.", facts)
    elif summary["is_error"]:
        notify(state, f":warning: {label}: Claude ended with {summary['subtype']}", tail(summary["result_text"], 600), facts)
    else:
        todos = core.format_todos(tracker.todos)
        notify(state, f":white_check_mark: {label}: Claude finished",
               "Re-running the tests with no network and no secrets." + (f"\n\n*Plan*\n{todos}" if todos else ""), facts)
    return summary


def phase_implement(cfg: dict) -> int:
    state = load_state()
    state["phase"] = "implement"
    save_state(state)
    claude_env()  # fail before installing anything when the key is missing
    ensure_venv(cfg, state)
    if state.get("followup"):
        n = len(state.get("followups") or []) or 1
        template = (APP / "prompts" / "followup.md").read_text(encoding="utf-8")
        conflicts = state.get("merge_conflicts") or []
        prompt = core.render_prompt(template, repo=state["repo"], branch=state["branch"], base=state["base"], task=state["task"],
                                    followup=state["followup"], pr_url=state.get("pr_url", "the PR"),
                                    conflicts="\n".join(f"- `{c}`" for c in conflicts) if conflicts else "none (the merge was clean)")
        summary = run_claude(cfg, state, prompt, f"Follow-up {n}", f"followup_{n}")
        state.setdefault("followup_runs", []).append(summary)
        return _end_claude_phase(state, summary, "implement_done", "implement_refused", f"Follow-up {n}")
    template = (APP / "prompts" / "implement.md").read_text(encoding="utf-8")
    prompt = core.render_prompt(template, repo=state["repo"], branch=state["branch"], base=state["base"], task=state["task"])
    state["implement"] = run_claude(cfg, state, prompt, "Implement", "implement")
    return _end_claude_phase(state, state["implement"], "implement_done", "implement_refused", "Implement")


def _end_claude_phase(state: dict, summary: dict, done: str, refused: str, label: str) -> int:
    """0 when Claude ended on its own (even with errors: its changes are still checked); 1 when the API refused the
    call, so the PC stops the run instead of testing and publishing work Claude never finished."""
    if summary.get("refused"):
        state["phase"] = refused
        save_state(state)
        notify(state, f":no_entry: {label}: the API refused the call ({summary.get('api_error_status') or 'error'})",
               "Nothing is tested or published. The workspace is kept: run again with -Resume once the API works.")
        return 1
    state["phase"] = done
    save_state(state)
    return 0


def review_for_fix(state: dict) -> dict | None:
    """The review whose findings the fix round must address: the one a post-review gate decided on, and also the last
    review when it was of the current head. A gate that sends failing tests back to fix must not drop those findings."""
    review = read_json(RUN / "review.json")
    if not isinstance(review, dict):
        return None
    if (read_json(RUN / "decision.json", {}) or {}).get("stage") == "post":
        return review
    sha = review.get("last_reviewed_sha")
    return review if sha and sha == state.get("head_sha") else None


def phase_fix(cfg: dict) -> int:
    state = load_state()
    claude_env()
    ensure_venv(cfg, state)   # before the round is counted: nothing here may use up a fix round without Claude
    state["round"] = int(state.get("round", 0)) + 1
    state["phase"] = f"fix_{state['round']}"
    save_state(state)
    verify = read_json(RUN / "verify.json", {}) or {}
    review = review_for_fix(state)
    template = (APP / "prompts" / "fix.md").read_text(encoding="utf-8")
    prompt = core.render_prompt(template, repo=state["repo"], branch=state["branch"], base=state["base"], task=state["task"],
                                pr_url=state.get("pr_url", "the PR"), round=str(state["round"]),
                                max_rounds=str(cfg["review"]["max_fix_rounds"]), feedback=core.feedback_text(verify, review))
    summary = run_claude(cfg, state, prompt, f"Fix round {state['round']}", f"fix_{state['round']}")
    state.setdefault("fixes", []).append(summary)
    if summary.get("refused"):
        state["round"] -= 1  # a refused call did no fix: the round is not used up
    return _end_claude_phase(state, summary, f"fix_{state['round']}_done", f"fix_{state['round'] + 1}_refused",
                             f"Fix round {state['round'] + (1 if summary.get('refused') else 0)}")


# ---------------------------------------------------------------------------
# verify (no secrets, no network)
# ---------------------------------------------------------------------------


def changed_files(base_sha: str) -> list[str]:
    tracked = git("diff", "--name-only", base_sha).splitlines()
    untracked = git("ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({p for p in tracked + untracked if p})


def fast_env() -> dict:
    """plain_env() plus the ia_fast_store pytest plugin, alone in its folder (so core.py or slack.py hide nothing)."""
    folder = Path(tempfile.gettempdir()) / "ia-pytest"
    folder.mkdir(exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("ia_fast_store.py"), folder / "ia_fast_store.py")
    env = plain_env()
    env["PYTHONPATH"] = os.pathsep.join(x for x in (str(folder), env.get("PYTHONPATH", "")) if x)
    env["PYTEST_ADDOPTS"] = (env.get("PYTEST_ADDOPTS", "") + " -p ia_fast_store").strip()
    return env


def run_tests(cmd: list[str], timeout: int, fast: bool = False) -> dict:
    """fast: with the ia_fast_store plugin (the full suite and the related tests). The changed tests and every second
    look at a failure run without it."""
    try:
        p = run(cmd, cwd=REPO, env=fast_env() if fast else plain_env(), timeout=timeout)
        out, code = (p.stdout or "") + (p.stderr or ""), p.returncode
    except subprocess.TimeoutExpired:
        out, code = f"timed out after {timeout}s", 124
    return {"cmd": cmd, "code": code, "pass_line": core.pass_line(out), "failed": core.failed_tests(out), "tail": tail(out, 8000),
            "all_failed": core.all_failures(out)}


def check_new_failures(r: dict, vcfg: dict) -> dict:
    """Adds new_failures: failures outside the known baseline files that fail again when run alone, one process (a test
    that only fails under the parallel load is not the change's fault)."""
    new = core.new_failures(r.pop("all_failed", []), vcfg.get("baseline_failure_files", []))
    unnamed = [n for n in new if n.endswith(core.UNLISTED)]   # cannot be run again by name: they stay failures
    new = [n for n in new if n not in unnamed]
    if new:
        files = sorted({n.split("::", 1)[0] for n in new})
        again = run_tests(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *files], vcfg["changed_tests_timeout_seconds"])
        if again["code"] != 124:
            still = set(again["all_failed"])
            # a file that cannot be collected reports the file, not its tests
            broken = {f for f in still if "::" not in f}
            r["flaky"] = [n for n in new if n not in still and n.split("::", 1)[0] not in broken]
            new = [n for n in new if n not in r["flaky"]]
        r["retry_tail"] = again["tail"]
    r["new_failures"] = new + unnamed
    return r


def related_test_files(changed_now: list[str], earlier: list[str], vcfg: dict) -> tuple[list[str], list[str]]:
    """The test files to run after a fix round: those that name a file changed in this round, the files of the failures the
    round had to fix, and the always-run list."""
    texts = {}
    for p in git("ls-files", "--cached", "--others", "--exclude-standard", "tests").splitlines():
        name = p.rsplit("/", 1)[-1]
        if (REPO / p).is_file() and ((name.startswith("test_") and name.endswith(".py")) or name.endswith(".cjs")):
            texts[p] = (REPO / p).read_text(encoding="utf-8", errors="replace")
    source = [p for p in changed_now if not core.is_test_path(p) or p.endswith(".cjs")]
    files, broad = core.related_tests(source, texts, int(vcfg.get("related_tests_limit", 60)))
    extra = [f.split("::", 1)[0] for f in earlier] + list(vcfg.get("always_tests", []))
    return sorted(set(files) | {f for f in extra if (REPO / f).is_file()}), broad


def suite_in_parts(vcfg: dict) -> dict:
    """The full suite as several pytest runs, one after another: the test workers grow to about 1 GB each over the whole
    suite, and two suites side by side filled the memory of Docker (2026-12-16). full_suite_split is the folder whose
    files are split over full_suite_parts runs; each folder of full_suite_whole is one run of its own (its tests need
    each other's imports). Any run without a result makes the whole suite one without a result (code 124)."""
    sizes = {}
    for p in sorted((REPO / vcfg["full_suite_split"]).rglob("test_*.py")):
        sizes[p.relative_to(REPO).as_posix()] = p.stat().st_size
    targets = core.split_files(sizes, int(vcfg["full_suite_parts"]))
    targets += [[d] for d in vcfg.get("full_suite_whole", []) if (REPO / d).is_dir()]
    until, done = time.monotonic() + vcfg["full_suite_timeout_seconds"], []
    for t in targets:
        left = until - time.monotonic()
        if left < 1:
            done.append({"code": 124, "pass_line": "", "failed": [], "tail": "no time left for this part", "all_failed": []})
            break
        done.append(run_tests(["bash", "-c", vcfg["full_suite_command"] + ' "$@"', "suite", *t], left,
                              fast=bool(vcfg.get("fast_store", True))))
    # 0 = passed, 1 = failures, 5 = no tests in that part; anything else (killed, out of memory, usage error) has no result
    codes = [0 if r["code"] == 5 else r["code"] for r in done]
    cut = any(c not in (0, 1) and not r["all_failed"] for c, r in zip(codes, done))
    bad = [r for r, c in zip(done, codes) if c] or done[-1:]
    return {"cmd": ["bash", "-c", vcfg["full_suite_command"]], "code": 124 if cut else max(codes, default=124),
            "pass_line": core.sum_pass_lines([r["pass_line"] for r in done]),
            "failed": [n for r in done for n in r["failed"]][:50], "tail": tail("\n".join(r["tail"] for r in bad), 8000),
            "all_failed": list(dict.fromkeys(n for r in done for n in r["all_failed"]))}


def run_full_suite(vcfg: dict, state: dict) -> dict:
    if int(vcfg.get("full_suite_parts", 1)) > 1:
        full = suite_in_parts(vcfg)
    else:
        full = run_tests(["bash", "-c", vcfg["full_suite_command"]], vcfg["full_suite_timeout_seconds"],
                         fast=bool(vcfg.get("fast_store", True)))
    full["command"] = vcfg["full_suite_command"]
    full = check_new_failures(full, vcfg)
    if full["code"] != 124:   # cut off: no result, so the next verify runs it again
        state["full_suite_last"] = {k: full[k] for k in ("code", "pass_line", "new_failures")}
    return full


def phase_verify(cfg: dict) -> int:
    """VERIFY_PART: "" = everything; "quick" = the changed and the related tests, with the full suite marked as still to
    run; "full" = only that full suite, on the published commit while the review agent reads it, added to verify.json."""
    part = os.environ.get("VERIFY_PART", "")
    state = load_state()
    vcfg = cfg["verify"]
    if part == "full":
        verify = read_json(RUN / "verify.json", {}) or {}
        verify["full_suite"] = run_full_suite(vcfg, state)
        if verify["full_suite"]["code"] != 124:
            verify.pop("full_suite_pending", None)   # a suite that was cut off leaves it, so the gate never reports a pass
        verify["ok"] = core.verify_ok(verify)
        write_json(RUN / "verify.json", verify)
        save_state(state)
        return 0
    changed = changed_files(state["base_sha"])
    source, tests = core.classify_changes(changed, vcfg)
    rule_ok = not (vcfg["require_test_changes"] and source and not tests)
    verify = {
        "changed": changed, "source": source, "tests": tests, "rule_ok": rule_ok,
        "rule_message": "" if rule_ok else f"{len(source)} source file(s) changed but no test file changed",
        "changed_tests": [],
    }
    if not changed:
        verify["rule_ok"], verify["rule_message"] = False, "nothing changed"
    # Until this phase ends, verify.json says so: if the container is stopped in the middle, the result of an earlier
    # round must not be read as this one's. The failures the round had to fix stay in it for the next try.
    before = read_json(RUN / "verify.json", {}) or {}
    write_json(RUN / "verify.json", {**verify, "cut_off": True, "ok": False, **{
        k: {"new_failures": before[k]["new_failures"]} for k in ("full_suite", "related_tests") if (before.get(k) or {}).get("new_failures")}})
    for cmd in core.test_commands([t for t in tests if (REPO / t).exists()]):
        r = run_tests(cmd, vcfg["changed_tests_timeout_seconds"])
        r.pop("all_failed")
        verify["changed_tests"].append(r)
    # The full suite runs once, on the first version of the change. After a fix round only the tests related to that
    # round run (and the ones it had to fix); the person who merges runs the full suite on what is merged.
    earlier = state.get("full_suite_last")
    if changed and earlier and not vcfg.get("full_suite_after_fix", False):
        must = [n for k in ("full_suite", "related_tests") for n in (before.get(k) or {}).get("new_failures", [])]
        now = [p for p in git("diff", "--name-only", "HEAD").splitlines()
               + git("ls-files", "--others", "--exclude-standard").splitlines() if p]
        files, broad = related_test_files(now, must, vcfg)
        if files:
            r = run_tests(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *vcfg.get("related_tests_args", []), *files],
                          vcfg["full_suite_timeout_seconds"], fast=bool(vcfg.get("fast_store", True)))
            verify["related_tests"] = {**check_new_failures(r, vcfg), "files": len(files), "too_broad": broad}
        verify["full_suite_earlier"] = earlier
    elif changed and vcfg.get("full_suite_command") and part == "quick":
        files, broad = related_test_files(changed, [], vcfg)
        if files:
            r = run_tests(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *vcfg.get("related_tests_args", []), *files],
                          vcfg["full_suite_timeout_seconds"], fast=bool(vcfg.get("fast_store", True)))
            verify["related_tests"] = {**check_new_failures(r, vcfg), "files": len(files), "too_broad": broad}
        verify["full_suite_pending"] = True
    elif changed and vcfg.get("full_suite_command"):
        verify["full_suite"] = run_full_suite(vcfg, state)
    verify["ok"] = core.verify_ok(verify)
    write_json(RUN / "verify.json", verify)
    state["phase"] = "verify_done"
    save_state(state)
    return 0


def verify_text(verify: dict) -> str:
    lines = []
    if not verify.get("rule_ok", True):
        lines.append(f":warning: {verify.get('rule_message')}")
    for r in verify.get("changed_tests", []):
        lines.append(f"{'✅' if r['code'] == 0 else '❌'} changed tests: {r.get('pass_line') or 'exit ' + str(r['code'])}")
    full = verify.get("full_suite")
    if full:
        lines.append(core.suite_line(full, "full suite"))
        lines += [f"   FAILED {n}" for n in full.get("new_failures", [])[:8]]
    related = verify.get("related_tests")
    if related:
        lines.append(core.suite_line(related, f"{related.get('files', 0)} related test files"))
        lines += [f"   FAILED {n}" for n in related.get("new_failures", [])[:8]]
    return "\n".join(lines) or "no tests ran"


# ---------------------------------------------------------------------------
# publish (open or update the PR)
# ---------------------------------------------------------------------------


def commit_changes(cfg: dict, state: dict, pr: dict) -> bool:
    """Stages everything and commits it as the runner's author. Returns False when there was nothing to commit."""
    git("add", "-A")
    merging = (REPO / ".git" / "MERGE_HEAD").exists()
    if not merging and run(["git", "diff", "--cached", "--quiet"], cwd=REPO, env=plain_env()).returncode == 0:
        return False
    left = core.conflict_marker_files(git("diff", "--cached", "-U0", "--no-color"))
    if left:
        raise RuntimeError(f"refusing to commit: conflict markers left in {', '.join(left[:10])}")
    task_ref = f"Task: {state['issue_url']}" if state.get("issue_url") else ""
    msg = core.commit_message(pr, task_ref, cfg["commit_trailer"])
    if state.get("round") and state.get("pr_number"):   # a fix on an open PR; local fix rounds go into one commit
        msg = msg.replace(pr["title"], f"Fix review round {state['round']}: {pr['title']}"[:100], 1)
    elif state.get("followup") and state.get("pr_number"):   # the follow-up's own commit (it also ends a conflicting merge)
        msg = msg.replace(pr["title"], f"Follow-up: {pr['title']}"[:100], 1)
    author = cfg["git_author"]
    p = run(["git", "-c", f"user.name={author['name']}", "-c", f"user.email={author['email']}", "commit", "-q", "-F", "-"],
            cwd=REPO, env=plain_env(), input_text=msg)
    if p.returncode != 0:
        raise RuntimeError(f"git commit failed: {(p.stderr or p.stdout).strip()[-500:]}")
    return True


def phase_commit(cfg: dict) -> int:
    """Local mode: commit on the branch in the workspace volume and leave a copy in the run folder. Never pushes."""
    state = load_state()
    if not state.get("branch") or not REPO.exists():
        notify(state, ":x: Setup did not finish", "There is nothing to commit. See the run folder on the PC.")
        return 1
    core.check_branch_safe(state["branch"], cfg["branch_prefix"], cfg["protected_branches"])
    verify = read_json(RUN / "verify.json", {}) or {}
    pr = core.normalize_pr(read_json(RUN / "pr.json"), state.get("task", ""))
    commit_changes(cfg, state, pr)
    base = state["base_sha"]
    ahead = int(git("rev-list", "--count", f"{base}..HEAD") or 0)
    if not ahead:
        state["phase"] = "no_changes"
        save_state(state)
        notify(state, ":heavy_minus_sign: The agent changed nothing (local mode)", tail(state.get("implement", {}).get("result_text", ""), 800))
        return 0
    state["head_sha"] = git("rev-parse", "HEAD")
    git("bundle", "create", "-q", str(RUN / "result.bundle"), f"refs/heads/{state['branch']}", f"^{base}", timeout=600)
    (RUN / "result.patch").write_text(git("format-patch", "--stdout", f"{base}..HEAD", timeout=600) + "\n", encoding="utf-8")
    (RUN / "pr_body.md").write_text(core.pr_body(pr, verify, state, cfg["pr_footer"]), encoding="utf-8")
    state.update(phase="local_done", local=True, tests_ok=core.verify_ok(verify), done=pr["done"])
    save_state(state)
    problems = [m for ok, m in ((pr["done"], "the agent said it could not finish"), (core.verify_ok(verify), "tests still fail")) if not ok]
    status = f"\n:warning: Not finished: {'; '.join(problems)}" if problems else ""
    notify(state, ":package: Committed locally, NOT pushed (local mode)",
           f"*{pr['title']}*\n*Branch:* `{state['branch']}` @ `{state['head_sha'][:10]}`\n"
           f"*Commits:* {ahead} on `{state['base']}` @ `{base[:10]}`\n\n*Tests*\n{verify_text(verify)}{status}\n\n"
           f"To open the PR later: `implement.ps1 -Resume {state['run_id']}`",
           [f"💰 *${state.get('cost_usd', 0.0):.2f}* total"])
    return 0


def free_branch_name(cfg: dict, state: dict, env: dict) -> None:
    """Before the first push: runs that go at the same time can pick the same name at setup (none of them is on GitHub
    yet). When the name is taken by other work, this run's branch gets the next free name. A branch that this run itself
    pushed before (a publish that stopped halfway: its tip is in our history) keeps its name."""
    heads = git("ls-remote", "--heads", "origin", f"refs/heads/{cfg['branch_prefix']}*", env=env)
    taken = {ln.split("refs/heads/", 1)[1]: ln.split()[0] for ln in heads.splitlines() if "refs/heads/" in ln}
    tip = taken.get(state["branch"])
    if not tip or run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", tip, "HEAD"], timeout=60).returncode == 0 \
            and tip != state["base_sha"]:
        return
    old = state["branch"]
    new = core.branch_name(cfg["branch_prefix"], state["run_id"], state["title"], set(taken))
    core.check_branch_safe(new, cfg["branch_prefix"], cfg["protected_branches"])
    git("branch", "-m", old, new)
    state["branch"] = new
    save_state(state)
    print(f"branch {old} is taken by another run: using {new}", flush=True)


def phase_publish(cfg: dict) -> int:
    state = load_state()
    if not state.get("branch") or not REPO.exists():
        notify(state, ":x: Setup did not finish", "There is nothing to publish. See the run folder on the PC.")
        return 1
    core.check_branch_safe(state["branch"], cfg["branch_prefix"], cfg["protected_branches"])
    verify = read_json(RUN / "verify.json", {}) or {}
    pr = core.normalize_pr(read_json(RUN / "pr.json"), state.get("task", ""))
    env = token_env()

    commit_changes(cfg, state, pr)
    if not int(git("rev-list", "--count", f"{state['base_sha']}..HEAD") or 0):
        state["phase"] = "no_changes"
        save_state(state)
        notify(state, ":heavy_minus_sign: The agent changed nothing, so no PR was opened",
               tail(state.get("implement", {}).get("result_text", ""), 800))
        return 0
    if not state.get("pr_number"):
        free_branch_name(cfg, state, env)
    push = ["git", "-C", str(REPO), "-c", "credential.helper=", "-c", f"credential.helper={GIT_CRED}", "push", "--quiet", "origin",
            f"HEAD:refs/heads/{state['branch']}"]
    p = run_gh(push, env=env, timeout=600)
    if p.returncode != 0:
        raise RuntimeError(f"git push failed: {(p.stderr or p.stdout).strip()[-800:]}")
    state["head_sha"] = git("rev-parse", "HEAD")

    body = core.pr_body(pr, verify, state, cfg["pr_footer"])
    (RUN / "pr_body.md").write_text(body, encoding="utf-8")
    if not state.get("pr_number"):
        cmd = ["gh", "pr", "create", "--repo", state["repo"], "--base", state["base"], "--head", state["branch"],
               "--title", pr["title"], "--body-file", str(RUN / "pr_body.md")]
        p = run(cmd, env=env, timeout=180)
        if p.returncode != 0 and _TRANSIENT.search(p.stderr or ""):
            # It may have opened the PR all the same: look before trying again, so there are never two.
            time.sleep(RETRY_WAITS[0])
            seen = run_gh(["gh", "pr", "list", "--repo", state["repo"], "--head", state["branch"], "--state", "open",
                           "--json", "url", "--jq", ".[].url"], env=env, timeout=120)
            if seen.returncode == 0:
                p = seen if seen.stdout.strip() else run(cmd, env=env, timeout=180)
        if p.returncode != 0:
            raise RuntimeError(f"gh pr create failed (branch {state['branch']} is pushed): {p.stderr.strip()[-500:]}")
        url = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
        state.update(pr_url=url, pr_number=int(url.rstrip("/").rsplit("/", 1)[-1]))
        verb = "opened"
    else:
        n = str(state["pr_number"])
        p = run_gh(["gh", "pr", "edit", n, "--repo", state["repo"], "--title", pr["title"], "--body-file", str(RUN / "pr_body.md")], env=env, timeout=180)
        if p.returncode != 0:
            raise RuntimeError(f"gh pr edit failed: {p.stderr.strip()[-500:]}")
        verb = "updated"
    state.update(phase="published", draft=False)
    save_state(state)
    notify(state, f":memo: PR #{state['pr_number']} {verb}",
           f"*<{state['pr_url']}|#{state['pr_number']} {slack._esc(pr['title'])}>*\n"
           f"Head `{state['head_sha'][:10]}`  ·  the local review agent checks it next\n\n*Tests*\n{verify_text(verify)}",
           cost_facts(state))
    return 0


# ---------------------------------------------------------------------------
# gate (decide) and ready (never merge)
# ---------------------------------------------------------------------------


def phase_gate(cfg: dict) -> int:
    """GATE_STAGE=peek: what "post" would decide now, written to peek.json only (no state, no message). The runner asks
    after the review, while the full suite still waits for its turn: a change that gets a fix anyway does not need it."""
    stage = os.environ.get("GATE_STAGE", "pre")
    peek = stage == "peek"
    if peek:
        stage = "post"
    state = load_state()
    verify = read_json(RUN / "verify.json", {}) or {}
    review = None
    if stage == "post":
        ledger = read_json(REVIEW_STATE / "ledger.json")
        review = core.review_record(ledger, int(state.get("pr_number") or 0), state.get("head_sha", ""))
        if not peek:
            write_json(RUN / "review.json", review or {})
    if not state.get("pr_number"):
        decision = {"action": "stop", "reason": "no PR was opened"}
    elif verify.get("cut_off"):
        decision = {"action": "stop", "reason": "the tests were cut off before they finished: no result for this version"}
    else:
        done = core.normalize_pr(read_json(RUN / "pr.json"), state.get("task", ""))["done"]
        decision = core.decide(stage, verify, review, int(state.get("round", 0)), int(cfg["review"]["max_fix_rounds"]), done,
                               fix_findings=bool(cfg["review"].get("fix_all_findings")),
                               after_pass_left=core.fixes_after_pass(state.get("decisions", []))
                               < int(cfg["review"].get("fix_rounds_after_pass", cfg["review"]["max_fix_rounds"])))
        if decision["action"] == "ready" and verify.get("full_suite_pending"):
            decision = {"action": "stop", "reason": "the review passed but the full test suite has no result"}
        elif decision["action"] == "review" and verify.get("full_suite_pending"):
            decision["full_suite"] = True   # the runner starts it next to the review
    decision.update(stage=stage, pr_number=state.get("pr_number"), head_sha=state.get("head_sha", ""))
    if peek:
        write_json(RUN / "peek.json", decision)
        return 0
    write_json(RUN / "decision.json", decision)
    state.setdefault("decisions", []).append(decision)
    save_state(state)
    if review is not None:
        notify(state, f":mag: Review: {review.get('verdict')}",
               f"*Head:* `{state['head_sha'][:10]}`\n*Findings:* {core.severity_counts(review.get('last_findings'))}\n"
               f"*Next:* {decision['action']}")
    if decision["action"] == "stop" and state.get("pr_number"):
        notify(state, ":raised_hand: Stopped: left for a person",
               f"*Why:* {decision['reason']}\n{state.get('pr_url')}", cost_facts(state))
    elif decision["action"] == "review":
        notify(state, ":mag: Tests pass: asking for a review", f"The local review agent reviews PR #{state['pr_number']} next.")
    elif decision["action"] == "fix" and stage == "pre":
        notify(state, f":wrench: Fix round {int(state.get('round', 0)) + 1}", f"*Why:* {decision['reason']}")
    return 0


def phase_ready(cfg: dict) -> int:
    """Reports the PR as passed after the review agent passed its exact head commit (and takes an older draft PR out
    of draft). Never merges."""
    state = load_state()
    decision = read_json(RUN / "decision.json", {}) or {}
    if decision.get("action") != "ready" or decision.get("stage") != "post":
        raise RuntimeError("ready refused: the last gate decision was not 'ready'")
    review = read_json(RUN / "review.json", {}) or {}
    head = state.get("head_sha", "")
    if review.get("verdict") not in core.PASS_VERDICTS or review.get("last_reviewed_sha") != head:
        raise RuntimeError("ready refused: no passing review for this head commit")
    env = token_env()
    n = str(state["pr_number"])
    p = run_gh(["gh", "pr", "view", n, "--repo", state["repo"], "--json", "state,isDraft,baseRefName,headRefName,headRefOid"], env=env, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"gh pr view failed: {p.stderr.strip()[-500:]}")
    pr = json.loads(p.stdout)
    problems = []
    if pr.get("state") != "OPEN":
        problems.append(f"state {pr.get('state')}")
    if pr.get("baseRefName") != cfg["base_branch"]:
        problems.append(f"base is {pr.get('baseRefName')}, not {cfg['base_branch']}")
    if pr.get("headRefName") != state["branch"]:
        problems.append("head branch changed")
    if pr.get("headRefOid") != head:
        problems.append("someone pushed after the review")
    if problems:
        notify(state, ":raised_hand: Not reported as passed", f"*Why:* {'; '.join(problems)}\n{state.get('pr_url')}")
        state["phase"] = "ready_refused"
        save_state(state)
        return 0
    if pr.get("isDraft"):
        p = run_gh(["gh", "pr", "ready", n, "--repo", state["repo"]], env=env, timeout=120)
        if p.returncode != 0:
            notify(state, ":raised_hand: Could not mark the PR ready for review", f"```{tail(p.stderr, 500)}```\n{state.get('pr_url')}")
            state["phase"] = "ready_failed"
            save_state(state)
            return 0
    # the full suite may have ended after the PR text was written
    body = core.pr_body(core.normalize_pr(read_json(RUN / "pr.json"), state.get("task", "")),
                        read_json(RUN / "verify.json", {}) or {}, state, cfg["pr_footer"])
    old = RUN / "pr_body.md"
    if not old.exists() or old.read_text(encoding="utf-8") != body:
        old.write_text(body, encoding="utf-8")
        p = run_gh(["gh", "pr", "edit", n, "--repo", state["repo"], "--body-file", str(RUN / "pr_body.md")], env=env, timeout=180)
        if p.returncode != 0:
            print(f"PR text not updated: {p.stderr.strip()[-300:]}")
    state.update(phase="ready_for_human", draft=False)
    save_state(state)
    notify(state, f":white_check_mark: PR #{state['pr_number']} ready for review",
           f"The review agent passed `{head[:10]}`. A person merges it (implement-agent never merges).\n{state.get('pr_url')}"
           + (f"\n\n:warning: {decision['reason']}" if "left after" in decision.get("reason", "") else ""),
           [f"🔁 {state.get('round', 0)} fix round(s)", f"💰 *${state.get('cost_usd', 0.0):.2f}* total"])
    return 0


PHASES = {"setup": phase_setup, "implement": phase_implement, "verify": phase_verify, "publish": phase_publish,
          "gate": phase_gate, "fix": phase_fix, "ready": phase_ready, "commit": phase_commit}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in PHASES:
        print(f"usage: python -m agent.main {{{'|'.join(PHASES)}}}", file=sys.stderr)
        return 2
    cfg = load_config()
    try:
        return PHASES[argv[1]](cfg)
    except Exception as e:  # noqa: BLE001 - report every failure to Slack, then fail the phase
        msg = f"{type(e).__name__}: {e}"
        print(msg, file=sys.stderr)
        state = load_state()
        state.setdefault("errors", []).append({"phase": argv[1], "error": msg[-1000:]})
        save_state(state)
        notify(state, f":x: Phase {argv[1]} failed", f"```{tail(msg, 800)}```")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
