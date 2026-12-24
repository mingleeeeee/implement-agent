# implement-agent

An unattended coding agent built on Claude Code. Give it a task and it writes the code **and its unit tests**, verifies
them in an isolated container, opens a pull request, and fixes what the reviewer finds. A person makes every merge.

```
task -> setup -> implement -> verify -> publish (PR) -> review -> ready for a human
                                ^                          |
                                +--------- fix <-----------+   (up to 3 rounds)
```

The review step is done by its companion, [review-agent](https://github.com/mingleeeeee/review-agent).

Highlights:
- **Least privilege**: every phase runs in its own container with only the secrets it needs; tests run with no network
  and no secrets.
- **Tests are a gate**: a source change without a test change fails.
- **Bounded cost**: a budget per Claude run, a cap on fix rounds, and a cost ledger.
- **No merge code path**: it never merges and never pushes to a protected branch.

This is a cleaned-up copy of a tool made for one private repository: names, IDs and project rules were replaced with
placeholders. Set `target_repo` and the commands in `config.json`, and adapt `prompts/`, before use. It needs Windows,
Docker Desktop, and an installed review-agent.

## How a run works

1. **setup**: clone `staging` (fixed in `config.json`; no other base) and create `impl-agent/<date>-<slug>`
2. **implement**: `claude -p` writes the code **and unit tests** (the prompt carries the repo's unit-test rule)
3. **verify**: with no secrets and no network, re-run the changed test files and the full suite. The
   full suite runs once per change: a failure outside `verify.baseline_failure_files` (that also fails alone) goes back to
   Claude as a fix round, and after a fix round only the related tests run. Whoever merges runs the full suite on the
   merged result. Source changes
   without test changes fail the unit-test rule.
4. **publish**: commit, push the branch (never force, never `main`/`staging`), open the PR against `staging`
   as a normal PR (not a draft).
5. **gate → review → gate**: the local review agent (`%USERPROFILE%\review-agent-local`, `local-run.ps1 -Pr N`)
   reviews the PR. `merge_ok` on the exact head commit is reported as a pass (an older draft PR is taken out of draft).
   **implement-agent never merges**: a person reviews and merges every PR. `merge_after_fixes`/`block`/failing tests lead to a **fix**
   round (Claude gets the findings), then verify, publish and review again, up to `review.max_fix_rounds` (3).
   With `review.fix_all_findings` (on), a `merge_ok` that still lists findings (minor, nit) also gets fix rounds;
   once the rounds are used up it is reported as a pass with the findings left over.
   `hold`/`needs_human`/rounds used up: stop and leave the PR for a human.
   A fix round always gets the findings of the last review of the current head, also when failing tests sent it back.
   A fix phase that fails before Claude runs uses up no round and stops the loop (rerun with `-Continue`).

Dependencies (`implement.setup_command`) are installed once per workspace, with up to two tries of
`implement.setup_timeout_seconds` (1800) each. A marker file in the venv records a clean install; a venv without it
(a timeout or failure left it half built) is removed and installed again. If both tries fail, the failure is posted
and Claude goes on (it has network and can install what is missing).

Each step is posted to Slack (incoming webhook). The review agent still posts its own review to `#claude-review-agent`.

## Costs

Every Claude run (the implementation and each fix round) is appended to
`%USERPROFILE%\implement-agent-local\ledger\costs.csv`:
`time_jst, run_id, step, status, cost_usd, turns, duration_s, model, branch, pr, title`.
The cost is what Claude Code reports (`total_cost_usd`). A run that ended without a final result (timed out or
crashed) has an empty cost and status `timed_out`/`no_result`: it is never guessed. Slack messages show the run's
cost, the run total and today's total. Each Claude run is capped by `implement.max_budget_usd` (25).

## Setup (once)

```powershell
cd C:\path\to\implement-agent
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\secret.ps1 -Name AGENT_ANTHROPIC_API_KEY -CopyFromReviewAgent
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\secret.ps1 -Name IMPL_GITHUB_TOKEN
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\secret.ps1 -Name SLACK_WEBHOOK_URL
```

`IMPL_GITHUB_TOKEN` is a separate fine-grained token (resource owner your-org, only `your-repo`):
**Contents: Read and write**, **Pull requests: Read and write**, Issues: Read, Metadata: Read. The org admin has
to approve it. The review agent's `TARGET_REPO_TOKEN` is not reused: it stays read-only.
`SLACK_WEBHOOK_URL` is the incoming webhook of the implement-agent progress channel.

## Run

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -Task "Add a CSV export to the audit log page"
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -TaskFile C:\path\task.md
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -Issue 812
```

Several runs can go at the same time: `parallel.runs` in the config limits the runs and `parallel.verify` the test phases. Both
give out their slots first come, first served. One run works on one branch, and reviews are serialized by the review agent. Files: `%USERPROFILE%\implement-agent-local\runs\<run id>\` (state, pr.json, verify.json,
claude.jsonl) and `implement.log`. A failed run keeps its Docker volume `impl-agent-<run id>` for inspection.

### Local mode (no GitHub token needed)

```powershell
git -C C:\path\to\your-repo fetch origin staging
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -Local -SourceRepo C:\path\to\your-repo -TaskFile C:\path\task.md
```

The PC bundles `refs/remotes/origin/staging` of `-SourceRepo` (`%USERPROFILE%\implement-agent-local\source\`);
setup clones from it with no token. The run is implement → verify → (fix → verify while tests fail, up to
`review.max_fix_rounds`) → commit. Nothing is pushed: the commit stays on the branch in the kept Docker volume, and
`runs\<run id>\result.bundle`, `result.patch` and `pr_body.md` hold a copy. Costs are recorded as usual.

Later, with the write token:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -Resume <run id>
```

pushes the branch (never forced), opens the PR and runs the review loop. Staging may have moved since the
run: the PR shows any conflict, and the branch is not rebased automatically.

## Continue a finished PR

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -Continue <run id>
```

For a run that already has a PR (for example a `merge_ok` with findings left before `fix_all_findings` existed):
a fresh workspace on the PR branch at the reviewed head, then gate(post) → fix → verify → publish → review …,
counting the run's earlier fix rounds. It refuses if someone pushed to the branch after the review.

### Follow-up work on the same PR

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\implement.ps1 -Continue <run id> -TaskFile C:\path\followup.md
```

For new work decided after the PR was opened (for example new rules in the task). Setup checks out the PR branch at
the reviewed head (refused if someone pushed after it) and merges the current `staging` into it: a clean merge is
committed by the runner, a conflicting one is left for Claude to resolve (`prompts/followup.md`), and the publish commit
then ends the merge. Commits with a conflict marker left in an added line are refused. The base becomes that staging
head, so verify checks the PR against today's staging, and the fix rounds start again from 0 (the earlier rounds stay in
`state.json` under `followups`). Then implement → verify → publish (the same PR, never forced) → review loop as usual;
the Claude run is a `followup_<n>` row in the cost ledger. Still no merge.

## A queue of tasks

Put task files into `%USERPROFILE%\implement-agent-local\pool\pending\` (taken in name order) and start one worker per task that may
run at the same time:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\pool-worker.ps1 -Name w1
```

A worker takes a file, runs it, moves it to `pool\done\` or `pool\failed\`, and ends when nothing is pending. A file whose first line is
`Continue-Run: <run id>` is follow-up work on that run's PR. `done` means that the run ended without an error: read the run's last line in
`implement.log` for what came out.

`Stack-On: <branch>` starts the new branch from another open PR of this agent instead of `staging` (only branches with the agent's own
prefix, at most one). Put it on line 3: the first line must stay the `# title`. The PR text then says which PR to merge first. When that PR
changes, merge its new head into this branch before the review.

## Before a PR is merged (done by the lead, never by the agent)

1. Staging moves while a PR is open: merge `origin/staging` into the PR branch and resolve the conflicts.
2. Run the related tests, commit, push to the PR branch, and let the review agent check the new head. A verdict counts for its own commit only.
3. Run the full suite on the merged tree and compare it with the last result of staging. The agent runs the full suite only once per task.
4. When the agent has to go on after such a push: `python scripts/accept_head.py <run folder>`. It takes over the PR's head when that commit
   contains the reviewed one; without it `-Continue` refuses.

## Security

- Secrets are DPAPI files; each phase container gets only the ones it needs, by name (`docker run -e NAME`).
- Claude's container has the Anthropic key only (no GitHub token, no Slack webhook in Claude's environment),
  `--cap-drop ALL`, runs as a non-root user, and has network access (needed for the API and `pip install`).
  A prompt injection in the repo or an issue could still read that key from inside the container.
- verify runs with `--network none` and no secrets. Before marking a PR ready, the agent re-checks base, head
  branch and head sha. There is no merge code path at all.

## Tests

```bash
tar --exclude=./.git -cf - . | docker run -i --rm python:3.12 sh -c 'pip install -q pytest; useradd -m t; mkdir /app && cd /app && tar xf - && chown -R t /app && su t -c "python -m pytest -q -p no:cacheprovider"'
powershell -NoProfile -ExecutionPolicy Bypass -File tests\implement.Tests.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File tests\pool.Tests.ps1
```

The agent's image holds Node, jq and Chromium. Without them, tests of the target repo fail that have nothing to do with the change.
