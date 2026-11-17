<p align="center">
  <img src="docs/banner.svg" alt="Claudexium" width="720">
</p>

<p align="center">
  <b>Point Claude Code and Codex at your repository. One builds, the other reviews and
  fixes — with a design approval step by default and checkpoints for detected changes.</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/loop-build%20·%20review%20·%20fix-8957e6">
  <img src="https://img.shields.io/badge/git-no%20auto--commits-238451">
  <img src="https://img.shields.io/badge/reviewer-fail--closed-b93a31">
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab">
  <img src="https://img.shields.io/badge/license-MIT-blue">
  <img src="https://img.shields.io/badge/tests-111%20passing%20·%20zero%20tokens-2769ca">
</p>

---

### 🩹 The problem

Run a single coding agent and **nobody reviews it** — its blind spots ship straight to your
branch. Let it loose on your repo and one stray `git reset --hard` or force-push can eat hours
of uncommitted work. And you become the message bus, hand-carrying context between tools and
babysitting rate limits.

### 💡 The idea

Claudexium puts **Claude Code and Codex in a builder → reviewer → fixer loop** over one real
working tree. Claude writes the next change; **Codex reviews the exact diff, files findings,
and re-reviews after the fix.** By default, you approve the design before implementation begins. The
orchestrator itself **never commits, resets, or pushes**; each turn is captured as a
snapshot you can usually revert.

## ✨ Why it's different

- 🤝 **Cross-provider review** — in Auto mode, medium/large sub-tasks are reviewed by the
  *other* provider whenever it is available; findings go to a fixer, then back to review.
- 🛟 **Snapshots that stay out of your Git state** — the orchestrator snapshots through a
  throwaway index, so it never touches your index, branch, or `HEAD`; revert refuses to
  overwrite newer work. (Agents themselves run with their CLI's own permissions — see
  [Local security](#-local-security-boundary).)
- 🚦 **Fail-closed** — a reviewer can't complete work without a valid decision, and an
  approved-design mismatch can't even invoke a model.
- 📐 **Approve the plan first** — the design is bound to a SHA-256 digest and executed as a
  validated dependency DAG, one node at a time.
- 😴 **Walk away** — Auto run drives the loop to done, waits out rate limits in
  `waiting_quota`, and resumes after a restart.
- 🧪 **111 tests, zero tokens** — safety contracts are exercised over real temporary Git
  repos and fake provider adapters.

<!-- ⭐ Star magnet: drop a screenshot of the dashboard + live DAG widget right here. -->

## 🔄 Current workflow

```mermaid
flowchart LR
    U["Human goal + Git repo"] --> D["Read-only design pass"]
    D --> A{"Human approval"}
    A -->|refine| D
    A -->|approve exact design digest| P["Validated sequential DAG"]
    P --> B["Builder"]
    B -->|READY_FOR_REVIEW| R["Reviewer"]
    R -->|NEEDS_FIX + findings| F["Fixer"]
    F -->|FIXED| R
    R -->|REVIEW_PASS| N{"More DAG nodes?"}
    N -->|yes| B
    N -->|no| C["Completed"]
    B -->|BLOCKED| H["Human attention"]
    R -->|BLOCKED or invalid protocol| H
    F -->|BLOCKED or fix limit| H
```

Provider names are preferences, not capabilities. By default Claude is the primary writer
and Codex is the reviewer. Either provider can substitute when available. In auto mode,
medium and large nodes require separation between the last writer and the next reviewer or
fixer when the other installed provider can provide it. Small nodes do not enforce that
separation, although the preferred reviewer is still selected first.

## ⚙️ Install

Requirements:

- Python 3.10 or newer.
- Git.
- `claude` and `codex` CLIs installed and logged in.
- A POSIX environment (such as macOS or Linux). Native Windows is not supported.
- Bash and `lsof` for the supplied run/management scripts.

```bash
git clone https://github.com/byron1688/claudexium.git
cd claudexium
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./run.sh
```

Open <http://127.0.0.1:8777>.

Your shell's default `python3` may be older than 3.10. Create the virtual environment with
an explicit 3.10+ interpreter; PEP 604 union types are evaluated at import time.

## 🚀 Start a task

1. Select **New task**.
2. Enter a path inside a Git repository with at least one commit, and a bounded development goal.
3. Optionally add initial context and choose the preferred builder and reviewer.
4. Start the task. A read-only design pass begins automatically.
5. Review the design and proposed DAG. Answer its questions or request changes, then approve.
6. Set models and reasoning effort in the workbench if needed. Run turns manually, or enable **Auto run**.

**Skip design** is an escape hatch that enters the work loop without an approved design or
DAG; avoid it for broad, architectural, or security-sensitive work.

A task should be one independently reviewable change, not the lifetime of an application.
Start a new task for a new feature or a change that needs a different design. Tasks do not
yet chain: a new task reviews from Git `HEAD`, so commit at trusted task boundaries.
Multiple tasks on one repository are serialized, not isolated; use separate Git worktrees
when you need isolation.

## 🧠 How it works

**Design gate.** The design pass runs read-only (Claude `plan` mode, Codex `read-only`
sandbox) and must return a complete design plus an `AGENTIC_TASKS:` DAG with ids,
dependencies, and `small | medium | large` risk. Duplicate ids, missing or self
dependencies, and cycles are rejected. Answering the design's questions resumes the same
design session and sends only your answer. Approval binds the exact text to a SHA-256
digest; every later prompt carries it, and a mismatch blocks execution.

**Roles.**

| Role | Preferred provider | Access | Decision |
|---|---|---|---|
| Design | Primary | Read-only | Design + `AGENTIC_TASKS` |
| Builder | Primary | Writes files | `READY_FOR_REVIEW` / `BLOCKED` |
| Reviewer | Reviewer | Writes files; prompted to fix only trivial issues | `REVIEW_PASS` / `NEEDS_FIX` + findings / `BLOCKED` |
| Fixer | Primary | Writes files | `FIXED` / `BLOCKED` |

A reviewer answer without exactly one valid decision is a protocol error: retried once,
then blocked; never treated as a pass. A review of a tree that has not changed since the
last `NEEDS_FIX` is skipped. Fix rounds are capped at 1 / 2 / 3 for small / medium / large
nodes; an exhausted cap marks the node `blocked` with its findings, and independent nodes
continue.

**Sessions and limits.** Claude and Codex keep separate sessions, rotated after four turns
and reset on model change, design approval, or revert. `max_rounds` limits auto mode only;
click the round counter to change it, and approving a plan raises it to fit the plan.
Rate-limited providers park auto mode in `waiting_quota` until the earliest retry time;
retrying a provider wakes the scheduler to check availability again. If a plan is finished
or has no runnable sub-tasks, reopen a sub-task before running it again.

**Follow-ups.** To ask for more after a task is done, send `@Claude <request>` or
`@Codex <request>`. That opens a follow-up sub-task as a builder turn, and its review covers
only the changes made since the request, not the work already accepted.

**Checkpoints.** Every turn is snapshotted through a temporary Git index, so your real
index, branch, and `HEAD` are untouched. Changed turns store a binary patch under
`tasks/<id>/checkpoints/`; **Revert** undoes the last one, restores the DAG progress that
went with it, and refuses if newer edits would be overwritten. A turn interrupted by a
crash or cancel is recovered into a checkpoint on restart. If the repository changes
between design and the first build, the drift is captured as a checkpoint and handed to the
builder instead of failing the task.

Full state machines, invariants, and the roadmap: [docs/architecture.md](docs/architecture.md).

## 🔒 Local security boundary

**Where your code goes:** the dashboard, task state, and checkpoints stay on your machine
(`127.0.0.1`, no telemetry). The **models are not local** — Claude Code and Codex use their
configured provider services, so prompts and repository context leave your machine exactly as
those CLIs already send them. This project adds no extra cloud account or API keys, and does
not make model inference local.

The server:

- binds to `127.0.0.1` through `run.sh`;
- rejects non-loopback socket peers;
- validates the `Host` header to reduce DNS-rebinding exposure;
- rejects state-changing browser requests with non-loopback `Origin` or `Referer`;
- sends `X-Frame-Options: DENY`, `nosniff`, and `no-referrer` headers;
- stores task directories as mode `0700` and sensitive files as `0600` where supported.

There is no JWT, user login, or multi-user authorization layer. Any process running as the
same local user can generally read the task files and can call the localhost API. Do not
bind this application to a LAN/public interface or place it behind a remote proxy without
adding real authentication, authorization, TLS, and threat-modelled isolation.

Task state contains repository paths, provider session IDs, prompts, summaries, findings,
and patches. Treat the `tasks/` directory as sensitive.

**What agents can do.** Claudexium does not sandbox the agents; each runs with its own CLI's
permissions in your repository:

| Turn | Claude Code | Codex |
|---|---|---|
| Design | `--permission-mode plan` (read-only) | `--sandbox read-only` |
| Build / fix / review | `acceptEdits`: edits files; shell commands not pre-approved are denied | `--sandbox workspace-write`: edits files and runs commands inside the workspace, no network |
| With build commands on | also pre-approves `npm`, `node`, `python`, `cargo`, test runners… | same, plus network access |

Pre-approving `node` or `python`, or running install scripts, allows arbitrary code. Codex
in `workspace-write` can run any command in the workspace, including `git`. The prompt tells
agents not to commit, reset, or rewrite history, but that is an instruction, not an enforced
control. Use Claudexium on repositories you trust, and commit or back up first.

## 🎛️ UI controls

- Design, refine, approve, or reject the design.
- Inspect and edit DAG risk labels; skip pending/blocked nodes.
- Select provider models and reasoning effort; the lists are read live from the installed
  CLIs (**↻ models** re-probes).
- Run the next role with Claude or Codex, enable/pause auto mode, cancel a live process,
  retry a provider, or revert the last checkpoint.
- Direct one turn with `@Claude` / `@Codex`.
- Use `/design`, `/approve`, `/reject`, `/auto`, `/pause`, `/cancel`, `/revert`,
  `/claude`, and `/codex`.

## ▶️ Run & manage

Foreground:

```bash
./run.sh                 # default port 8777; refuses an occupied port
./run.sh 8780            # alternate port
ACD_RELOAD=1 ./run.sh    # development reload mode
```

Supervised background process:

```bash
./manage.sh start
./manage.sh status
./manage.sh logs 100
./manage.sh restart
./manage.sh stop
```

`manage.sh` verifies the process command and working directory before stopping a listener;
it refuses to kill an unrelated application occupying the configured port. Set
`ACD_PORT` to change its managed port.

Model lists are not hardcoded. Codex models and their reasoning efforts come from the
installed CLI's `codex app-server` `model/list`. Claude Code does not provide a model list
to this dashboard, so the
dashboard parses the aliases and effort levels advertised by `claude --help` (aliases such
as `opus` always resolve to the latest model) and adds any extra models your account is
offered. Results are cached for five minutes (30 seconds after a failed probe) and refreshed in
the background, so launching an agent never waits on discovery; "model: default" lets the CLI decide and
remains available if discovery fails.

## 🧪 Tests

```bash
./.venv/bin/python -m unittest discover -s tests -v
```

The current suite has **111 tests** over temporary Git repositories and fake provider
adapters. It covers adapter protocols, error classification, checkpoints and recovery,
quota fallback, localhost middleware, design approval and integrity, session reset,
sequential DAG scheduling, finding/fixer convergence, fail-closed review decisions, and
restart persistence, DAG-aware revert, and lock retention after a hard server kill with
a surviving simulated CLI. It spends no Claude or Codex tokens.

## 🚧 Current limitations

- No parent/child task lineage; a follow-up request continues inside the same task.
- New-task first review is based on Git `HEAD`, so existing dirty work is included.
- No automatic worktree isolation or parallel writers.
- No deterministic validation runner or approved command profiles.
- No OS-enforced read-only reviewer role.
- No OS-level prevention of agent-issued Git/network commands during write roles.
- Risk labels influence cross-provider independence but do not form a deterministic
  security/path policy.
- Runtime authority remains per-task JSON, not SQLite/WAL.
- Localhost-only single-user control plane; no remote authentication.

See [docs/architecture.md](docs/architecture.md) for the exact current architecture,
invariants, and roadmap.

## 🤝 Contributing & security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## 📄 License

[MIT](LICENSE)

---

<p align="center"><sub>Claudexium is an independent local orchestration project and is not affiliated with Anthropic or OpenAI.</sub></p>
