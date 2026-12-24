"""Pure helpers for implement-agent (no I/O beyond what the caller passes in), so they are easy to test."""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))

# ---------------------------------------------------------------------------
# Task and branch naming
# ---------------------------------------------------------------------------


def task_title(task: str, limit: int = 72) -> str:
    """First non-empty line of the task that is not an instruction line for the runner (`Reference-Branch:`, `Stack-On:`,
    `Continue-Run:`), without markdown heading marks, cut to `limit` characters."""
    for line in (task or "").splitlines():
        line = line.strip().lstrip("#").strip()
        if line and not _DIRECTIVE_LINE.match(line):
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return "untitled task"


_DIRECTIVE_LINE = re.compile(r"^(Reference-Branch|Stack-On|Continue-Run):")
_REF_LINE = re.compile(r"^Reference-Branch:[ \t]*(\S+)[ \t]*$", re.MULTILINE)
_REF_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
MAX_REFERENCES = 3


def reference_branches(task: str) -> list[str]:
    """Branches named by `Reference-Branch: <name>` lines in the task: older work the agent may read (never build on).
    Only plain branch names (no `..`, no leading `-`, no `.lock`), at most MAX_REFERENCES, in order, without repeats."""
    out: list[str] = []
    for name in _REF_LINE.findall(task or ""):
        name = name.removeprefix("refs/heads/")
        if not _REF_NAME.match(name) or ".." in name or "//" in name or name.endswith((".lock", "/", ".")):
            raise ValueError(f"bad Reference-Branch name: {name!r}")
        if name not in out:
            out.append(name)
    if len(out) > MAX_REFERENCES:
        raise ValueError(f"at most {MAX_REFERENCES} Reference-Branch lines")
    return out


_STACK_LINE = re.compile(r"^Stack-On:[ \t]*(\S+)[ \t]*$", re.MULTILINE)


def stack_branch(task: str, prefix: str) -> str | None:
    """The branch of a `Stack-On: <name>` line: an open PR of this agent that the new branch starts from, because the
    task needs code that is not on the base branch yet. Only the agent's own branches (`prefix`), at most one."""
    names = list(dict.fromkeys(n.removeprefix("refs/heads/") for n in _STACK_LINE.findall(task or "")))
    if not names:
        return None
    if len(names) > 1:
        raise ValueError("at most one Stack-On line")
    name = names[0]
    if not name.startswith(prefix) or not _REF_NAME.match(name) or ".." in name or "//" in name or name.endswith((".lock", "/", ".")):
        raise ValueError(f"bad Stack-On name: {name!r} (it must be a branch of this agent: {prefix}…)")
    return name


def stack_note(stack: dict, base: str) -> str:
    """The paragraph appended to the task so Claude knows that its branch starts from another open PR."""
    return (f"\n## Your branch starts from another open PR\nThe checkout is branch `{stack['branch']}` at `{stack['sha'][:10]}`, not plain "
            f"`{base}`: that PR is not merged yet and your task builds on it. Use its code as it is. Change its files only where the "
            "task says so, never repeat its work, and describe only your own changes in the PR text.")


def reference_dir_name(branch: str) -> str:
    """Folder name for a reference branch under <workspace>/reference/ ("feat/par-01-r1" -> "feat__par-01-r1")."""
    return branch.replace("/", "__")


def reference_note(refs: list[dict]) -> str:
    """The paragraph appended to the task so Claude knows where the reference copies are."""
    if not refs:
        return ""
    lines = ["", "## Reference code (read-only copies, set up for you)"]
    for r in refs:
        lines.append(f"- Branch `{r['branch']}` at `{r['sha'][:10]}` (merge base with the base branch: `{r['merge_base'][:10]}`) "
                     f"is copied to `{r['path']}`; its commit list since the merge base is in `{r['path']}.log`, and "
                     f"its full diff against the merge base in `{r['path']}.diff`.")
    lines.append("These are older work on another base. Read them for ideas and tested logic, but build on the current base "
                 "branch: re-check every file you take against today's code, port only what the task needs, and never copy "
                 "the reference folder into the repository.")
    return "\n".join(lines)


def slugify(text: str, limit: int = 40) -> str:
    """ASCII slug for a branch name. Non-ASCII text (e.g. Japanese) drops out; an empty result becomes 'task'."""
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")
    slug = slug[:limit].rstrip("-")
    return slug or "task"


def branch_name(prefix: str, run_id: str, title: str, existing: set[str] | frozenset = frozenset()) -> str:
    """`<prefix><run date>-<slug>`, with -2, -3 … appended when that name is already on the remote."""
    date = run_id.split("-", 1)[0]
    base = f"{prefix}{date}-{slugify(title)}"
    name, n = base, 2
    while name in existing:
        name, n = f"{base}-{n}", n + 1
    return name


class UnsafeBranch(ValueError):
    pass


def check_branch_safe(branch: str, prefix: str, protected: list[str]) -> None:
    """The runner only ever pushes to its own new branches: never a protected one, never outside the prefix."""
    if not prefix or not branch.startswith(prefix) or len(branch) <= len(prefix):
        raise UnsafeBranch(f"branch {branch!r} is not under {prefix!r}")
    if branch in protected or branch.split("/")[-1] in protected:
        raise UnsafeBranch(f"branch {branch!r} is protected")
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or ".." in branch or branch.endswith((".", "/", ".lock")):
        raise UnsafeBranch(f"branch {branch!r} is not a plain ref name")


def task_from_issue(issue: dict) -> str:
    """Task text from `gh issue view --json number,title,body,url`."""
    body = (issue.get("body") or "").strip()
    return f"{issue.get('title', '').strip()}\n\nGitHub issue #{issue.get('number')}: {issue.get('url', '')}\n\n{body}".strip()


def render_prompt(template: str, **values: str) -> str:
    return template.format(**values)


# ---------------------------------------------------------------------------
# Changed files and the unit-test rule
# ---------------------------------------------------------------------------


def classify_changes(paths: list[str], verify_cfg: dict) -> tuple[list[str], list[str]]:
    """(source files, test files) among the changed paths, by the same rule as the repo's commit hook."""
    exts = tuple(verify_cfg["source_extensions"])
    skip = tuple(verify_cfg["non_source_prefixes"])
    source, tests = [], []
    for p in paths:
        if is_test_path(p):
            tests.append(p)
        elif p.endswith(exts) and not p.startswith(skip):
            source.append(p)
    return source, tests


def is_test_path(p: str) -> bool:
    name = p.rsplit("/", 1)[-1]
    return (
        p.startswith("tests/")
        or "/test/" in f"/{p}"
        or name.startswith("test_")
        or re.search(r"\.test\.[cm]?[jt]sx?$", name) is not None
        or re.search(r"_test\.py$", name) is not None
    )


def test_commands(test_paths: list[str]) -> list[list[str]]:
    """Commands that run the changed test files: pytest for Python, `node --test` for *.test.mjs/js.

    A tests/*.cjs harness is driven from a tests/test_*.py, so it runs through pytest, not here.
    """
    py = sorted(p for p in test_paths if p.endswith(".py") and p.rsplit("/", 1)[-1].startswith("test_"))
    node = sorted(p for p in test_paths if re.search(r"\.test\.m?js$", p))
    cmds = []
    if py:
        # many files one after another ran into the time limit on 2026-12-17 (13 files, about 1,000 tests)
        workers = ["-n", "4", "--dist", "worksteal"] if len(py) > 3 else []
        cmds.append(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", *workers, *py])
    if node:
        cmds.append(["node", "--test", *node])
    return cmds


_PYTEST_LINE = re.compile(r"^=*\s*((?:\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected)(?:, )?)+.*?)\s*=*$")
_NODE_LINE = re.compile(r"^[#ℹ]\s*(pass|fail)\s+(\d+)\s*$")


def pass_line(output: str) -> str:
    """The summary line of a pytest or `node --test` run ('12 passed in 3.2s', 'node: 5 pass, 0 fail')."""
    found = ""
    node: dict[str, str] = {}
    for raw in (output or "").splitlines():
        line = raw.strip()
        m = _PYTEST_LINE.match(line)
        if m:
            found = m.group(1).strip()
        n = _NODE_LINE.match(line)
        if n:
            node[n.group(1)] = n.group(2)
    if node:
        node_text = f"node: {node.get('pass', '0')} pass, {node.get('fail', '0')} fail"
        found = f"{found}; {node_text}" if found else node_text
    return found


# A failed subtest is printed as "SUBFAILED(x='1') tests/test_a.py::T::test_y" or "SUBFAILED[msg] tests/...": leaving
# it out hid a real failure on 2026-12-17.
_FAIL_LINE = re.compile(r"\s*(?:FAILED (\S+\.py\S*.*?)|ERROR (\S+\.py\S*.*?)|SUBFAILED\S*(?: .*?)?? (\S+\.py::\S.*?))(?: - .*)?$")


def _fail_lines(output: str) -> list[tuple[str, str]]:
    """(kind, test id) of every FAILED, SUBFAILED and ERROR line, in order, repeats included."""
    out = []
    for ln in (output or "").splitlines():
        m = _FAIL_LINE.match(ln)
        if m:
            out.append(("error", m.group(2)) if m.group(2) else ("failed", m.group(1) or m.group(3)))
    return out


def failed_tests(output: str, limit: int = 15) -> list[str]:
    return list(dict.fromkeys(name for kind, name in _fail_lines(output) if kind == "failed"))[:limit]


UNLISTED = "failure(s) that pytest counted but did not name"


def all_failures(output: str) -> list[str]:
    """Every FAILED, SUBFAILED and ERROR test id of a pytest run (failed_tests() is the short list for people). When the
    summary line counts more failures than the lines name, one more entry says so: a failure must never be lost."""
    lines = _fail_lines(output)
    out = list(dict.fromkeys(name for _, name in lines))
    counted = re.search(r"(\d+) failed", pass_line(output))
    missing = int(counted.group(1)) - sum(kind == "failed" for kind, _ in lines) if counted else 0
    if missing > 0:
        out.append(f"{missing} {UNLISTED}")
    return out


def split_files(sizes: dict[str, int], parts: int) -> list[list[str]]:
    """The test files in parts of about the same size (largest first, each to the smallest part); never an empty part."""
    out, total = [[] for _ in range(max(1, parts))], [0] * max(1, parts)
    for f in sorted(sizes, key=lambda p: (-sizes[p], p)):
        i = total.index(min(total))
        out[i].append(f)
        total[i] += max(1, sizes[f])
    return [p for p in out if p]


def sum_pass_lines(lines: list[str]) -> str:
    """One pytest summary for several runs ('3 failed, 20 passed in 12.0s'); a run without a summary is named."""
    counts, seconds, missing = {}, 0.0, 0
    for ln in lines:
        found = re.findall(r"(\d+) (failed|passed|skipped|deselected|xfailed|xpassed|warnings?|errors?|subtests passed)", ln or "")
        missing += not found
        for n, what in found:
            what = {"warning": "warnings", "error": "errors"}.get(what, what)
            counts[what] = counts.get(what, 0) + int(n)
        m = re.search(r" in ([\d.]+)s", ln or "")
        seconds += float(m.group(1)) if m else 0.0
    order = ("failed", "passed", "skipped", "deselected", "xfailed", "xpassed", "warnings", "errors", "subtests passed")
    text = ", ".join(f"{counts[k]} {k}" for k in order if k in counts) or "no result"
    return f"{text} in {seconds:.1f}s ({len(lines)} parts{f', {missing} without a result' if missing else ''})"


def new_failures(failures: list[str], baseline_files: list[str]) -> list[str]:
    """Failures outside the files that are known to fail in this container on the base branch too."""
    known = set(baseline_files or [])
    return [f for f in failures if f.split("::", 1)[0] not in known]


def related_tests(source: list[str], test_files: dict[str, str], limit: int) -> tuple[list[str], list[str]]:
    """(test files that name a changed source file, source files left out because more than `limit` tests name them).

    test_files: {path: text} of the test_*.py files and the *.cjs harnesses. A Python module counts as named on an
    import line or as "<name>.py"; any other file by its file name. A test that names a matching harness counts too."""
    found: set[str] = set()
    broad = []
    for p in source:
        name = p.rsplit("/", 1)[-1]
        stem = re.escape(name.rsplit(".", 1)[0])
        rx = re.compile(re.escape(name) if not name.endswith(".py") else
                        rf"(?m)^\s*(?:from|import)\b[^\n]*\b{stem}\b|\b{stem}\.py\b")
        hit = {t for t, text in test_files.items() if rx.search(text)}
        harness = [t.rsplit("/", 1)[-1] for t in hit if not t.endswith(".py")]
        hit |= {t for t, text in test_files.items() if t.endswith(".py") and any(h in text for h in harness)}
        hit = {t for t in hit if t.endswith(".py")}
        if len(hit) > limit:
            broad.append(p)
        else:
            found |= hit
    return sorted(found), broad


# ---------------------------------------------------------------------------
# Claude stream-json → progress
# ---------------------------------------------------------------------------

_TODO_MARK = {"completed": "✅", "in_progress": "⏳", "pending": "▫️"}


def format_todos(todos: list[dict]) -> str:
    lines = []
    for t in todos:
        mark = _TODO_MARK.get(t.get("status", ""), "▫️")
        text = t.get("activeForm") if t.get("status") == "in_progress" and t.get("activeForm") else t.get("content", "")
        lines.append(f"{mark} {text}")
    return "\n".join(lines)


@dataclass
class StreamTracker:
    """Reads `claude -p --output-format stream-json` lines; keeps the latest todo list and the final result."""

    todos: list[dict] = field(default_factory=list)
    todos_changed: bool = False
    tool_calls: int = 0
    result: dict | None = None
    last_text: str = ""
    # One `claude -p` run can end more than once: when a background task it started finishes, Claude wakes up and
    # emits another `result`. total_cost_usd is cumulative for the session; num_turns and duration_ms are per part.
    turns: int = 0
    duration_ms: float = 0.0
    cost_usd: float = 0.0

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            return
        kind = ev.get("type")
        if kind == "assistant":
            for block in (ev.get("message") or {}).get("content") or []:
                if block.get("type") == "tool_use":
                    self.tool_calls += 1
                    if block.get("name") == "TodoWrite":
                        todos = (block.get("input") or {}).get("todos")
                        if isinstance(todos, list) and todos != self.todos:
                            self.todos = todos
                            self.todos_changed = True
                elif block.get("type") == "text" and block.get("text", "").strip():
                    self.last_text = block["text"].strip()
        elif kind == "result":
            self.result = ev
            self.turns += int(ev.get("num_turns") or 0)
            self.duration_ms += float(ev.get("duration_ms") or 0)
            self.cost_usd = max(self.cost_usd, float(ev.get("total_cost_usd") or 0.0))

    def take_todo_update(self) -> str | None:
        """The todo list as text if it changed since the last call."""
        if not self.todos_changed:
            return None
        self.todos_changed = False
        return format_todos(self.todos)

    def summary(self) -> dict:
        r = self.result or {}
        return {
            "finished": self.result is not None,
            "is_error": bool(r.get("is_error")) if self.result else True,
            "subtype": r.get("subtype", "no_result"),
            "cost_usd": self.cost_usd,
            "turns": self.turns,
            "duration_s": round(self.duration_ms / 1000),
            "tool_calls": self.tool_calls,
            "result_text": (r.get("result") or self.last_text or "")[-1500:],
            # the API refused the call (429 usage limit, 401, 5xx...): Claude did not finish the work, whatever it did before
            "refused": bool(self.result) and bool(r.get("is_error")) and (
                r.get("api_error_status") is not None or str(r.get("result") or "").startswith("API Error")),
            "api_error_status": r.get("api_error_status"),
        }


# ---------------------------------------------------------------------------
# pr.json, commit message and PR body
# ---------------------------------------------------------------------------


def normalize_pr(raw: dict | None, task: str) -> dict:
    """pr.json as Claude wrote it, with safe defaults for anything missing or of the wrong type."""
    raw = raw if isinstance(raw, dict) else {}
    title = raw.get("title") if isinstance(raw.get("title"), str) and raw["title"].strip() else task_title(task)
    title = " ".join(title.split())[:72]
    summary = raw.get("summary") if isinstance(raw.get("summary"), str) else ""
    tests = [t for t in raw.get("tests", []) if isinstance(t, str)] if isinstance(raw.get("tests"), list) else []
    return {
        "title": title,
        "summary": summary.strip() or "(the agent wrote no summary)",
        "tests": tests,
        "test_result": raw.get("test_result") if isinstance(raw.get("test_result"), str) else "",
        "done": raw.get("done") is True,
        "valid": bool(raw),
    }


def conflict_marker_files(diff_u0: str) -> list[str]:
    """Files whose added lines (in `git diff --cached -U0` output) hold a merge conflict marker line."""
    out: list[str] = []
    current = ""
    for line in diff_u0.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("+") and not line.startswith("+++") and (
                line.startswith("+<<<<<<< ") or line.startswith("+>>>>>>> ") or line == "+=======" or line == "+<<<<<<<" or line == "+>>>>>>>"):
            if current and current not in out:
                out.append(current)
    return out


def commit_message(pr: dict, task_ref: str, trailer: str) -> str:
    first_para = pr["summary"].split("\n\n", 1)[0].strip()
    body = "\n\n".join(x for x in (first_para, task_ref) if x)
    return f"{pr['title']}\n\n{body}\n\n{trailer}".strip() + "\n"


def verify_ok(verify: dict) -> bool:
    """The unit-test rule, the changed tests, and no new failure in the full suite (or in the related tests after a fix).
    Tests that were cut off (the container stopped, or the related tests ran out of time) are not a pass."""
    if verify.get("cut_off") or (verify.get("related_tests") or {}).get("code") == 124:
        return False
    return (bool(verify.get("rule_ok")) and all(r.get("code") == 0 for r in verify.get("changed_tests", []))
            and not any((verify.get(k) or {}).get("new_failures") for k in ("full_suite", "related_tests")))


def suite_line(r: dict, what: str) -> str:
    """One line for the full suite / related tests: how many failures are new, or that all are the known ones."""
    result = r.get("pass_line") or "exit " + str(r.get("code"))
    if r.get("code") == 0:
        return f"✅ {what}: {result}"
    if r.get("code") == 124:
        return f"❌ {what}: did not finish in time, so it has no result"
    if r.get("new_failures"):
        return f"❌ {what}: {result} ({len(r['new_failures'])} new)"
    known = " (only files that also fail on the base branch here)" if r.get("pass_line") else ""
    return f"⚠️ {what}: {result}{known}"


def pr_body(pr: dict, verify: dict, state: dict, footer: str) -> str:
    lines = ["## Summary", "", pr["summary"], ""]
    if state.get("stack_on"):
        lines[:0] = [f"> **Stacked on `{state['stack_on']['branch']}`: merge that PR first.** Until then the diff on this page also shows "
                     "its changes.", ""]
    if state.get("issue_url"):
        lines += [f"Task: {state['issue_url']}", ""]
    else:
        lines += ["<details><summary>Task given to the agent</summary>", "", "```", state.get("task", "")[:6000], "```", "", "</details>", ""]
    lines += ["## Tests", ""]
    if not verify.get("rule_ok", False):
        lines.append(f"- ⚠️ {verify.get('rule_message', 'unit-test rule not met')}")
    for r in verify.get("changed_tests", []):
        mark = "✅" if r.get("code") == 0 else "❌"
        result = r.get("pass_line") or "exit " + str(r.get("code"))
        lines.append(f"- {mark} `{' '.join(r['cmd'])}` → {result}")
    full = verify.get("full_suite")
    if full:
        lines.append(f"- {suite_line(full, 'full suite (`' + full.get('command', '') + '`)')}")
        for name in full.get("new_failures") or full.get("failed", []):
            lines.append(f"  - FAILED `{name}`")
    if verify.get("full_suite_pending"):
        lines.append("- ⏳ full suite: running next to the review; the PR is not reported as passed before it has a result")
    related = verify.get("related_tests")
    if related:
        lines.append(f"- {suite_line(related, str(related.get('files', 0)) + ' test files related to this change')}")
        for name in related.get("new_failures", []):
            lines.append(f"  - FAILED `{name}`")
    earlier = verify.get("full_suite_earlier")
    if earlier:
        lines.append(f"- {suite_line(earlier, 'full suite, run before the latest fixes and not repeated after them')}")
    if pr.get("test_result"):
        lines.append(f"- Agent's own last run: {pr['test_result']}")
    lines.append("")
    lines.append("Tests above were re-run by the runner in a container with no network and no secrets.")
    if not pr.get("done", False):
        lines += ["", "> ⚠️ The agent reported the task as **not finished**; it stops here for a human."]
    lines += ["", "Review gate: the local review agent reviews this exact head commit. If it does not pass (`merge_ok`),",
              "the agent fixes the findings and asks for another review. **implement-agent never merges**: a person",
              "reviews and merges this PR."]
    run_line = f"Run `{state.get('run_id', '')}`"
    if state.get("round"):
        run_line += f" · fix round {state['round']}"
    cost = state.get("cost_usd")
    if isinstance(cost, (int, float)):
        run_line += f" · cost ${cost:.2f}"
    lines += ["", run_line, "", footer]
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------
# Review gate: what happens after the local review agent looked at the PR
# ---------------------------------------------------------------------------

PASS_VERDICTS = ("merge_ok",)
FIX_VERDICTS = ("merge_after_fixes", "block")


def review_record(ledger: dict | None, pr_number: int, head_sha: str) -> dict | None:
    """The review agent's ledger entry for this PR, only if it reviewed exactly this head commit."""
    rec = ((ledger or {}).get("prs") or {}).get(str(pr_number))
    if not isinstance(rec, dict) or not head_sha or rec.get("last_reviewed_sha") != head_sha:
        return None
    return rec


def decide(stage: str, verify: dict, review: dict | None, round_no: int, max_rounds: int, done: bool = True,
           fix_findings: bool = False, after_pass_left: bool = True) -> dict:
    """Next step of the loop.

    stage "pre"  (after verify): tests ok → "review"; else "fix" while rounds are left, then "stop".
    stage "post" (after the review agent): merge_ok → "ready" (report the pass; a person merges; the agent never
    merges). With fix_findings, a merge_ok that still lists findings (minor, nit) → "fix" while rounds are left,
    then "ready" with the findings left over. after_pass_left=False: the fix rounds allowed after a first pass are
    used up (review.fix_rounds_after_pass), so a pass is "ready" even with rounds left. fixable findings → "fix" while rounds are left;
    anything else (hold, needs_human, no review of this head) → "stop".
    A task the agent itself reported as unfinished always stops: a human decides what is missing.
    """
    rounds_left = round_no < max_rounds
    if not done:
        return {"action": "stop", "reason": "the agent reported the task as not finished"}
    if not verify_ok(verify):
        if rounds_left:
            return {"action": "fix", "reason": "tests or the unit-test rule failed"}
        return {"action": "stop", "reason": f"tests still fail after {round_no} fix round(s)"}
    if stage == "pre":
        return {"action": "review", "reason": "tests pass"}
    if review is None:
        return {"action": "stop", "reason": "the review agent did not review this head commit"}
    verdict = review.get("verdict", "")
    if verdict in PASS_VERDICTS:
        left = [f for f in review.get("last_findings") or [] if isinstance(f, dict)]
        if fix_findings and left:
            if rounds_left and after_pass_left:
                return {"action": "fix", "reason": f"review verdict {verdict} with {len(left)} finding(s) to fix "
                                                   f"({severity_counts(left)})"}
            return {"action": "ready", "reason": f"review verdict {verdict}; {len(left)} finding(s) left after "
                                                 f"{round_no} fix round(s) ({severity_counts(left)})"}
        return {"action": "ready", "reason": f"review verdict {verdict}"}
    if verdict in FIX_VERDICTS:
        if rounds_left:
            return {"action": "fix", "reason": f"review verdict {verdict}"}
        return {"action": "stop", "reason": f"review verdict still {verdict} after {round_no} fix round(s)"}
    return {"action": "stop", "reason": f"review verdict {verdict or 'missing'} needs a human"}


def fixes_after_pass(decisions: list) -> int:
    """How many fix rounds were spent on findings of a review that already passed (the gate's own earlier decisions)."""
    return sum(1 for d in decisions or [] if isinstance(d, dict) and d.get("action") == "fix"
               and any(str(d.get("reason", "")).startswith(f"review verdict {v} with") for v in PASS_VERDICTS))


def feedback_text(verify: dict, review: dict | None, limit: int = 30000) -> str:
    """What the fix round must address: failing tests first, then the review agent's findings."""
    parts = []
    if not verify.get("rule_ok", True):
        parts.append(f"### Unit-test rule\n\n{verify.get('rule_message')}. Add unit tests for the changed source files.")
    for r in verify.get("changed_tests", []):
        if r.get("code") != 0:
            parts.append(f"### Failing tests: `{' '.join(r['cmd'])}` (exit {r.get('code')})\n\n```\n{r.get('tail', '')[-6000:]}\n```")
    for key, what in (("full_suite", "the full suite"), ("related_tests", "the tests related to your last change")):
        r = verify.get(key) or {}
        if r.get("new_failures"):
            names = "\n".join(f"- `{n}`" for n in r["new_failures"][:40])
            parts.append(f"### New failures in {what}\n\nThese tests do not fail on the base branch. Fix the code (or the test, "
                         f"when the task changes what it checks):\n{names}\n\n```\n{(r.get('retry_tail') or r.get('tail', ''))[-6000:]}\n```")
    if review:
        lines = [f"### Review agent verdict: {review.get('verdict')}"]
        for f in review.get("last_findings") or []:
            if not isinstance(f, dict):
                continue
            where = f"{f.get('file', '')}:{f.get('line', '')}".strip(":")
            lines.append(f"- **[{f.get('severity', '?')}] {f.get('title', '')}** ({where})\n  Evidence: {f.get('evidence', '')}\n"
                         f"  Suggested fix: {f.get('suggested_fix', '')}")
        parts.append("\n".join(lines))
    text = "\n\n".join(parts) or "(no specific feedback)"
    return text if len(text) <= limit else text[:limit] + "\n…(cut)"


def severity_counts(findings: list) -> str:
    c = {"blocker": 0, "major": 0, "minor": 0, "nit": 0}
    for f in findings or []:
        if isinstance(f, dict) and f.get("severity") in c:
            c[f["severity"]] += 1
    return f"B{c['blocker']} M{c['major']} m{c['minor']} n{c['nit']}"


# ---------------------------------------------------------------------------
# Cost ledger (costs.csv on the PC, one row per Claude run)
# ---------------------------------------------------------------------------

COST_FIELDS = ["time_jst", "run_id", "step", "status", "cost_usd", "turns", "duration_s", "model", "branch", "pr", "title"]


def cost_row(state: dict, step: str, summary: dict, model: str, now: datetime | None = None) -> dict:
    """One costs.csv row. A run with no final result (killed, crashed) has no reported cost: it is left empty,
    never guessed, and the status says so."""
    now = (now or datetime.now(JST)).astimezone(JST)
    if not summary.get("finished"):
        status = "timed_out" if summary.get("timed_out") else "no_result"
    else:
        status = "error" if summary.get("is_error") else "ok"
    return {
        "time_jst": now.strftime("%Y-%m-%d %H:%M"),
        "run_id": state.get("run_id", ""),
        "step": step,
        "status": status,
        "cost_usd": f"{summary.get('cost_usd', 0.0):.4f}" if summary.get("finished") else "",
        "turns": summary.get("turns", 0),
        "duration_s": summary.get("duration_s", 0),
        "model": model,
        "branch": state.get("branch", ""),
        "pr": state.get("pr_number") or "",
        "title": " ".join(str(state.get("title", "")).split())[:120],
    }


def cost_csv_line(row: dict, header: bool) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COST_FIELDS, lineterminator="\n")
    if header:
        w.writeheader()
    w.writerow(row)
    return buf.getvalue()


def day_total(csv_text: str, day: str) -> float:
    """Total reported cost on one JST day (YYYY-MM-DD) in costs.csv text."""
    total = 0.0
    for r in csv.DictReader(io.StringIO(csv_text or "")):
        if (r.get("time_jst") or "").startswith(day) and r.get("cost_usd"):
            try:
                total += float(r["cost_usd"])
            except ValueError:
                pass
    return round(total, 4)
