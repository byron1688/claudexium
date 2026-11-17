# Claudexium Architecture and Safety Contract

> Current implementation specification, audited against the repository on 2026-08-23.
> Sections labelled **Current** describe shipped behavior. Sections labelled **Roadmap**
> are not implementation claims.

Claudexium is a single-user, localhost control plane that coordinates Claude Code and
Codex CLI processes against one real Git working tree. It provides a human design gate, a
sequential dependency DAG, a builder/reviewer/fixer state machine, provider fallback,
durable task state, live browser events, and reversible tree-to-tree checkpoints.

The current schema version is `2`. Existing schema-v1 task state is migrated when loaded.

## 1. Product boundary

### 1.1 Current responsibilities

The control plane owns:

- task lifecycle and role transitions;
- provider process execution and cancellation;
- provider session IDs and rotation;
- design text, approval digest, and design feedback;
- proposed and approved DAG nodes;
- reviewer findings and fixer convergence state;
- provider health, retry times, usage, and cost counters;
- temporary-index Git snapshots, checkpoint patches, and safe revert;
- per-task messages and Server-Sent Event delivery;
- local persistence under `tasks/<task-id>/`.

The target repository owns:

- application source and configuration;
- the real Git working tree, index, branch, and history;
- project-level architecture and product documentation;
- test/build tooling invoked by agents.

Orchestration artifacts are intentionally outside the target repository. The dashboard
does not export its design or runtime files into the project automatically.

### 1.2 Data and cloud boundary

The FastAPI server, UI, runtime state, and checkpoints are local. The server adds no
dashboard telemetry and binds to loopback by default.

Claude Code and Codex are external CLI clients. Their model inference is normally provided
by their configured cloud services. Prompts, repository excerpts, tool output, and model
responses are governed by each CLI's account and provider policy. Claudexium does not make
those provider calls local and does not override provider retention or training settings.

The provider subprocesses currently inherit the dashboard process environment. There is
no environment allowlist or secret broker. Operators must not start the dashboard with
unnecessary secrets in its environment.

### 1.3 Non-goals in the current release

- Multi-user or multi-tenant service.
- Public/LAN deployment.
- Local model inference.
- Autonomous Git commits, branches, merges, or pushes.
- Parallel isolated writers.
- Deterministic test execution outside agent tool access.
- A complete command, network, secret, or filesystem capability policy.

## 2. Component model

```mermaid
flowchart TB
    subgraph Browser["Browser on localhost"]
        UI["Single-page dashboard"]
    end

    subgraph Control["FastAPI control plane"]
        API["REST actions"]
        SSE["SSE event stream"]
        TM["TaskManager"]
        TS["Task state machine"]
        GL["Per-repository async lock"]
        GS["Git snapshot/checkpoint layer"]
    end

    subgraph Providers["Provider adapters"]
        CA["Claude CLI"]
        CO["Codex CLI"]
    end

    subgraph LocalState["Local private state"]
        SJ["state.json"]
        CT["CONTEXT.md"]
        DS["DISCUSSION.md"]
        AR["artifacts/DESIGN.md"]
        CP["checkpoints/*.patch"]
    end

    REPO["Target Git working tree"]
    CLOUD["Configured model providers"]

    UI <-->|"HTTP + SSE"| API
    API --> TM --> TS
    TS --> GL --> GS --> REPO
    TS --> CA
    TS --> CO
    TS <--> LocalState
    CA <-->|"provider-defined network/data path"| CLOUD
    CO <-->|"provider-defined network/data path"| CLOUD
```

## 3. Durable task model

### 3.1 Storage layout

```text
tasks/<task-id>/
  state.json
  CONTEXT.md
  DISCUSSION.md
  artifacts/
    DESIGN.md
  checkpoints/
    attempt-<n>.patch
```

`state.json` is the runtime authority. It contains the current phase/status, design text
and digests, sessions, provider state, model/effort choices, messages, DAG nodes, findings,
checkpoints, and active recovery boundary.

`artifacts/DESIGN.md` is a human-readable mirror written by the orchestrator. Editing that
file does not update the approved runtime design. `CONTEXT.md` holds the initial goal and
starting context. `DISCUSSION.md` is a compact provider handoff blackboard.

State writes use a temporary file, `flush`, `fsync`, and `os.replace`. Task directories and
checkpoint directories are hardened to mode `0700`; task files are hardened to `0600`
where the filesystem supports POSIX permissions.

### 3.2 Task identity and baseline

Task IDs are unique slugs derived from the instruction. A task stores the canonical Git
repository root after initialization.

The first `review_base_tree` is currently `HEAD^{tree}`, not a snapshot of the working tree
at task creation. This intentionally includes half-finished uncommitted work in the first
review, but it also means a new task in the same repository may re-review dirty changes produced
by an older task. Parent/child task lineage is not implemented. A follow-up request inside
a finished task (`@Agent <request>`) does get its own baseline: it opens a follow-up
sub-task as a builder turn and anchors `review_base_tree` at the tree it started from.

### 3.3 Restart behavior

All task directories with a readable `state.json` are loaded on startup. A task persisted
as `running` is restored as `idle` and receives a recovery message. If an in-flight turn
recorded `active_before_tree`, restart/cancel recovery snapshots the current working tree
and captures any interrupted edits as a checkpoint.

Tasks with auto mode still enabled are resumed by the application lifespan startup path.
Provider PIDs are never trusted across restart and are reset to `None`.

## 4. State machines

### 4.1 Design/work phase

```mermaid
stateDiagram-v2
    [*] --> designing: normal new task or explicit Design
    designing --> awaiting_design_approval: complete design captured
    designing --> designing: incomplete or invalid design
    awaiting_design_approval --> designing: reject/refine with feedback
    awaiting_design_approval --> work: approve design digest
    [*] --> work: skip-design compatibility path
    work --> designing: explicit redesign
```

`Task.__init__` defaults to `work` for persisted legacy compatibility. `TaskManager.create`
starts a design pass by default unless `skip_design` is selected.

### 4.2 Work-role loop

```mermaid
stateDiagram-v2
    [*] --> builder
    builder --> reviewer: READY_FOR_REVIEW or missing writer decision
    builder --> blocked: BLOCKED
    reviewer --> done: REVIEW_PASS
    reviewer --> fixer: NEEDS_FIX plus findings
    reviewer --> reviewer: first protocol error retry
    reviewer --> blocked: repeated protocol error or BLOCKED
    fixer --> reviewer: FIXED or missing fixer decision
    fixer --> blocked: BLOCKED or fix-round limit
    done --> builder: next ready DAG node
    done --> completed: no remaining node
```

Builder/fixer missing decisions currently default toward review (`READY_FOR_REVIEW` or
`FIXED`). Reviewer completion is fail-closed: no valid reviewer decision can complete a
node.

Legacy reviewer decisions are accepted only for migration/compatibility:

- `DONE` maps to `REVIEW_PASS`.
- `CONTINUE` maps to `NEEDS_FIX` only when findings are present; otherwise it is a protocol
  error.

### 4.3 Runtime status

Important statuses include:

- `idle`: ready for a manual or auto turn;
- `running`: one provider process owns the task turn;
- `waiting_quota`: auto mode is sleeping until the earliest known retry;
- `paused`: auto mode stopped or hit its safety-round ceiling;
- `blocked`: human action is required;
- `completed`: all required review stages/nodes passed;
- `error`: an unexpected durable-boundary error occurred.

Status and phase are separate. For example, a design phase may be `running` or `idle` while
awaiting another pass.

## 5. Design gate

### 5.1 Read-only design pass

A new design pass (the first one, or **Run design pass** after a rejection) starts without
a provider session ID; prior human feedback is inserted into the fresh prompt.

Answering the design's open questions (**refine**) resumes the design conversation's own
session on the provider that wrote it and sends only the answer, so the repository is not
re-scanned and the design is not re-sent. The resumed turn stays read-only. If that
provider is unavailable, the refine falls back to a fresh pass with the answer inlined.
Design sessions are never reused for implementation turns.

Current adapter modes:

| Provider | Design invocation | Enforcement boundary |
|---|---|---|
| Claude | `--permission-mode plan` | Claude tool/permission mode |
| Codex | `exec --sandbox read-only` | Codex sandbox |

The agent is instructed to inspect the repository and return the complete design in its
final Markdown response. The orchestrator rejects obviously short or path-only design
responses. It does not trust an agent-created external plan file.

### 5.2 DAG output

The design prompt requests:

```text
AGENTIC_TASKS:
- t1 [small] deps=() : Implement one bounded result
- t2 [medium] deps=(t1) : Integrate and validate the result
```

The parser preserves node IDs and dependencies, then validates:

- at least one parsed node when a plan block is present;
- unique IDs;
- dependencies reference existing IDs;
- no self-dependency;
- at least one dependency-free root;
- no dependency cycle.

A malformed present block remains in the design gate. For compatibility, a complete design
without any `AGENTIC_TASKS:` block can still be approved and runs as one implicit task.

Node fields currently persisted are `id`, `title`, `risk`, `deps`, `status`, `findings`,
and `fix_rounds`. Per-node acceptance criteria, intended files, validation commands, and
capability requirements are not structured fields yet; they exist only if the design text
describes them.

### 5.3 Approval and integrity

After a valid design pass:

1. The exact response is stored in `design_text`.
2. SHA-256 is stored in `design_digest`.
3. The current working-tree snapshot is stored in `repo_tree_at_design`.
4. The orchestrator writes `artifacts/DESIGN.md` with author/tree metadata.
5. The task waits for explicit human approval.

Approval copies `design_digest` into `design_approved_digest`, binds the current tree as
`implementation_base_tree`, validates and activates the first DAG root, clears findings,
and resets both provider implementation sessions.

Every builder, reviewer, and fixer prompt receives an `APPROVED DESIGN CONTRACT` block
containing the full exact design and approved digest. This block is sent even when the CLI
session is resumed. The contract explicitly overrides stale session assumptions and asks
reviewers to check the diff against the approved design.

Before any work turn, the orchestrator recomputes SHA-256 from persisted `design_text`. If
the text, `design_digest`, and `design_approved_digest` do not match, the task fails closed
to `blocked` before invoking a provider.

### 5.4 Current drift policy

The current policy absorbs drift; it does not invalidate approval:

1. At approval, a tree change since design generation is recorded as an external
   checkpoint and staged as context for the first builder.
2. Immediately before the first build, a change since approval is checked again under the
   per-repository lock, recorded, and staged for reconciliation.
3. The builder continues against the current working tree.

This policy is optimized for a half-finished repository that a human may edit while the
dashboard is open. It is not a strict design-to-tree assurance boundary. A strict mode
requiring redesign or explicit reconfirmation is roadmap work.

## 6. Sequential DAG scheduler

Approved nodes start as `pending`. The first dependency-free node becomes `active`. Only
one node is active at a time.

After `REVIEW_PASS`:

- the current node becomes `done`;
- its resolved findings/fix count are retained for the UI;
- the first pending node whose dependencies are all `done` becomes active;
- the next role resets to `builder`.

A blocked node is recorded as `blocked`. The scheduler may continue with an independent
ready node. A node that depends on a blocked node remains pending and unreachable. When no
ready node remains, the whole task becomes `blocked` unless every node is done.

The human may change `small | medium | large` risk on proposed or unfinished live nodes and
may skip pending/blocked nodes. Completed-node risk is displayed as immutable in the UI.

### 6.1 Current risk semantics

Risk is not a deterministic security classifier. In auto mode it controls only whether
cross-provider role separation is required:

- `medium` and `large`: when possible, the reviewer must differ from the last writer and
  the fixer must differ from the reviewer who filed findings;
- `small`: separation is not enforced, although role preference still normally selects the
  configured reviewer.

Manual directed turns are intentionally unconstrained by this independence rule. Risk does
not currently inspect changed paths, migrations, authentication code, lockfiles, network
operations, failed tests, or secrets.

## 7. Roles, permissions, and protocol

### 7.1 Provider preference

`primary_agent` is preferred for `builder` and `fixer`. `reviewer_agent` is preferred for
`reviewer`. The two configured preferences must differ. Availability and provider health
may cause substitution.

### 7.2 Current permission matrix

| Role | Filesystem/tool mode | Can modify repository in practice? |
|---|---|---|
| Design | Claude plan / Codex read-only | Intended and adapter-configured read-only |
| Builder | Claude acceptEdits / Codex workspace-write | Yes |
| Reviewer | Claude acceptEdits / Codex workspace-write | Yes; prompt permits only trivial edits |
| Fixer | Claude acceptEdits / Codex workspace-write | Yes |

Reviewer/fixer separation is enforced by workflow and output protocol, not by an OS
read-only reviewer sandbox. A reviewer that ignores the prompt can edit files. Any such
change is still snapshotted and visible, and a non-trivial reviewer edit must be reported as
`NEEDS_FIX` by protocol, but the adapter does not prevent it.

Normal write-role agents can run provider-supported shell/tools. The instruction not to
commit, reset, stash, switch branches, rewrite history, or perform unrelated work is prompt
policy. There is no command interceptor or OS-level protection of `.git` from an agent
process.

### 7.3 Reviewer findings

Reviewer output uses:

```text
AGENTIC_FINDINGS:
- [low|medium|high|critical] path/to/file: concrete problem
AGENTIC_DECISION: REVIEW_PASS | NEEDS_FIX | BLOCKED
AGENTIC_SUMMARY: compact handoff
```

Findings are parsed into records with identity, severity, file, note, and status. A fixer
receives all open findings plus the accumulated diff range. After the fixer returns, open
findings are marked fixed and the reviewer rechecks the full builder+fixer diff against the
unchanged stage review base.

Invalid reviewer combinations fail closed:

- no single recognized final decision;
- `REVIEW_PASS` with findings;
- `NEEDS_FIX` without parseable findings.

One protocol retry is allowed. A second invalid result blocks the task. Repeated
review/fixer cycles block after the configured three-round convergence cap.

## 8. Provider sessions and prompts

Claude and Codex have separate session IDs and turn counters. A provider session resumes
for at most `max_session_turns` successful turns (default `4`), then rotates. Changing a
provider's model resets only that provider's session and increments a generation counter so
an in-flight old-model session ID cannot be written back afterward.

Design approval resets both implementation sessions. Safe revert also resets provider
sessions because prior conversation may describe code that no longer exists.

Fresh work prompts include initial context from `CONTEXT.md`. All work prompts include:

- approved design contract when one exists;
- recent compact handoffs from `DISCUSSION.md`;
- overall goal;
- current DAG node and risk when active;
- exact role protocol;
- accumulated diff tree IDs for reviewer/fixer;
- open findings for fixer;
- optional user instruction and captured drift note.

Prompts are supplied through stdin, not command-line argv.

## 9. Git snapshot and revert contract

### 9.1 Snapshot algorithm

The orchestrator snapshots without using the user's index:

1. Create a temporary index path under the private task directory.
2. Set `GIT_INDEX_FILE` for snapshot commands.
3. Run `git read-tree HEAD`.
4. Run `git add -A` against the temporary index, excluding common editor/OS noise.
5. Run `git write-tree` and retain the tree object ID.
6. Remove the temporary index.

The literal `git add` command is used, but never against the user's real index. Snapshot
operations do not change the current branch or `HEAD`.

### 9.2 Turn checkpoint

Each provider call records `before_tree` before execution and `after_tree` after execution,
including failed or rate-limited turns that changed files. A changed turn receives a binary
`git diff --binary <before> <after>` patch stored in the task checkpoint directory.

Usage is counted and changed work is checkpointed before the orchestration logic branches
on provider success. This prevents a failed provider process from leaving invisible edits.

### 9.3 Revert

Revert considers the latest changed, revertible checkpoint. It verifies that the current
tree still equals that checkpoint's `after_tree`; otherwise it refuses to overwrite newer
external changes. It reverse-applies the binary patch through the real working tree only
after this boundary check.

Revert does not rewrite history. It resets sessions and adjusts the active review baseline
so the next provider does not rely on reverted context.

### 9.4 Git safety limitation

The checkpoint subsystem itself does not commit, checkout, reset, stash, merge, or push.
That is distinct from provider tool access: a normal Claude/Codex write turn can invoke Git
or network commands if the provider permits them. Prompt instructions are defense in depth,
not a hard `.git` sandbox. High-value repositories should use a disposable branch/worktree,
backups, and human monitoring until command enforcement is implemented.

## 10. Concurrency

Each Task has a run lock, so one design/work turn owns a task at a time. Tasks pointing to
the same canonical repository share an in-process repository lock. This serializes
snapshot/provider/checkpoint sections across those tasks.

The lock does not provide isolation:

- tasks still share one working tree;
- a human/editor can change files outside the process lock;
- separate dashboard processes do not share the in-memory lock;
- there is no automatic Git worktree per task.

Parallel writer execution is therefore outside the current contract.

## 11. Auto mode and provider failure

Auto mode loops while enabled and not completed/blocked. Before each turn it:

1. checks the successful-round limit;
2. determines the next role;
3. applies current cross-provider independence rules;
4. selects an eligible provider;
5. waits for quota reset or blocks when no usable provider remains;
6. executes one durable turn and repeats.

`max_rounds` is enforced only in auto mode. At the limit, auto mode pauses. Manual runs can
continue and can exceed the displayed denominator. The limit is editable live (click the
round counter; `set-max-rounds`, 1–200). Approving a plan raises it, never lowers it, to the
plan's worst case: per node, build + review plus one fix/re-review pair per allowed fix
round (small 1, medium 2, large 3).

A reviewer turn is skipped when the tree is identical to the one its last `NEEDS_FIX`
judged and the turn carries no new instruction: after a duplicate review the findings are
routed to the fixer; if the fixer itself changed nothing, the task blocks for a human.

Provider failures are classified as rate limit, authentication/fatal, timeout, transient,
or other fatal conditions. Known retry times are persisted. If both providers are limited,
the task enters `waiting_quota` until the earliest retry. A dashboard shutdown preserves
auto-mode intent so startup can resume pending work.

The provider call timeout is configurable per task, clamped between 30 seconds and six
hours. Cancellation terminates the provider process and then runs interrupted-edit
recovery.

## 12. Local HTTP security

### 12.1 Enforced controls

`run.sh` binds Uvicorn to `127.0.0.1` and advertises that bind address to the application.
The server refuses a configured non-loopback bind unless `ACD_ALLOW_NONLOCAL=1` is set.

HTTP middleware additionally:

- verifies the actual socket peer is loopback;
- verifies the request URL/Host resolves to a loopback host;
- rejects state-changing requests whose supplied Origin or Referer is non-loopback;
- denies framing;
- disables static/index caching;
- sends `nosniff` and `no-referrer` headers.

The socket-peer check prevents a forged `Host: 127.0.0.1` header from making a remote
client appear local if the process is accidentally bound broadly.

### 12.2 Not enforced

There is no:

- user authentication, JWT, session cookie, or CSRF token;
- authorization by repository or action;
- TLS termination;
- API rate limiting;
- local process/user isolation;
- provider prompt/data-loss-prevention layer;
- sanitized provider environment;
- command allowlist, network allowlist, or secret broker.

Any same-user local process can generally access both the API and private task files. The
application must not be exposed remotely without a new threat model and implementation.

## 13. HTTP and UI contract

Primary endpoints:

```text
GET  /                                  dashboard
GET  /api/config                        model/effort suggestions
GET  /api/tasks                         task summaries
POST /api/tasks                         create task
GET  /api/tasks/<id>                    full state
GET  /api/tasks/<id>/events             SSE state/activity stream
POST /api/tasks/<id>/action             all task controls
```

Actions include message, directed run, auto/resume, design, approve/reject/refine design,
pause, cancel, revert, model/effort/role changes, provider retry, node risk edit, and node
skip.

The UI renders:

- design/build/review/validated workflow state;
- provider model, effort, health, usage, and live activity;
- proposed or live DAG nodes, dependency/risk/status, findings, and skip controls;
- design discussion and approval gate;
- persistent messages with SSE reconnection dedup;
- manual provider, auto, cancel, and revert controls.

There is no task archive/delete, parent task, or project-level memory UI. Follow-up work
continues inside the finished task rather than as a linked child task.

## 14. Operations

Running, managing, and configuring the dashboard (`run.sh`, `manage.sh`, model discovery) is
documented in the README ([Run & manage](../README.md)). One contract matters here:
`manage.sh` verifies both the Uvicorn command and the dashboard working directory before
stopping a listener, and refuses to kill an unrelated application on the configured port.

## 15. Verification

The test command is:

```bash
./.venv/bin/python -m unittest discover -s tests -v
```

The current suite contains 111 tests and uses fake provider adapters plus temporary Git
repositories, so it consumes no provider tokens. Covered contracts include:

- Claude/Codex stdin, JSON events, decision parsing, and resume invocation;
- error and quota classification;
- temporary-index snapshots and safe revert, including byte-exact patches;
- concurrent task creation with the same instruction;
- failed/interrupted-turn checkpoint recovery;
- provider fallback and restart resume;
- localhost peer/Host/Origin middleware;
- design completeness, feedback, approval, integrity, session reset, and reload;
- drift absorption before approval/first build;
- DAG parsing, validation, scheduling, risk edit, and skip;
- reviewer findings, fixer re-review, convergence cap, and fail-closed protocol;
- duplicate-review skip, no-op fixer stop, live round limit, and plan-scaled budget;
- build-policy-specific prompt validation and foreground-command instructions;
- model change during an in-flight turn;
- private task filesystem modes.

These are orchestration tests. They do not prove provider sandbox behavior across every CLI
version, prevent a malicious repository script, or validate an arbitrary target project.

## 16. Roadmap: not implemented

### P0: permission and execution boundary

1. Run reviewer turns in an adapter-enforced read-only mode, including resumed sessions.
2. Give builder/fixer a sanitized environment and explicit secret references.
3. Add command/network policy and protect `.git` from provider-issued history mutations.
4. Separate deterministic validation from free-form agent shell execution.
5. Surface provider/cloud data disclosure and per-task consent in the UI.

### P1: iterative project development

1. Add `parent_task_id`, `baseline_tree`, `result_tree`, and immutable completed-task
   records.
2. Create a follow-up task from the previous result snapshot instead of defaulting review
   to Git `HEAD`.
3. Add project memory discovery (`AGENTS.md`, architecture, ADR, API/security contracts)
   without replaying every old task conversation.
4. Add an approved-design amendment flow instead of overwriting a completed task's audit
   history.
5. Add isolated Git worktrees before any parallel writer scheduling.

### P1: stronger design and validation contracts

1. Add structured per-node acceptance criteria, intended components, capabilities, and
   validation profiles.
2. Add deterministic risk escalation from changed paths and runtime evidence; agents may
   recommend stricter risk but cannot lower policy risk.
3. Offer a strict drift mode that requires redesign or explicit human reconfirmation.
4. Add final whole-plan validation and assurance records before completion.

### P2: persistence and operations

1. Move mutable runtime authority to SQLite/WAL with versioned migrations if task volume or
   concurrency justifies it.
2. Version design/review/validation artifacts with provenance and approval timestamps.
3. Add task archive/delete, notifications, health/hang monitoring, and explicit retry UI.
4. Add log redaction and bounded retention for prompts, events, and patches.

## 17. Source map

```text
orchestrator.py       task state, design/DAG, roles, checkpoints, auto loop
agents.py             Claude/Codex process adapters and output/error parsing
server.py             FastAPI routes, SSE, loopback security middleware
static/index.html     dashboard structure
static/app.js         UI state rendering and actions
static/styles.css     dashboard styling
model_catalog.py      live model/effort discovery from the installed CLIs
run.sh                foreground loopback launch
manage.sh             verified local process management
tests/                orchestration, adapter, and HTTP security tests
```

## 18. Invariants summary

The current release is intended to preserve these invariants:

1. Work cannot start while a task is inside the design approval gate.
2. An approved design mismatch cannot invoke a provider.
3. A reviewer cannot complete work without a valid fail-closed decision.
4. Reviewer/fixer re-review covers the accumulated stage diff.
5. A provider turn's file changes are checkpointed even when the provider fails.
6. Revert refuses to overwrite a newer working tree.
7. Snapshot commands never use the user's real Git index.
8. One process serializes turns that target the same canonical repository.
9. Task state survives dashboard restart at a durable boundary.
10. Remote socket peers cannot control the default localhost server.

These invariants do **not** imply that normal write-role provider processes are unable to
run Git/network commands, that reviewer access is OS read-only, that model inference is
local, or that separate dashboard processes/worktrees are isolated. Those are explicit
roadmap boundaries above.
