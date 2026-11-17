"""Persistent Claude/Codex collaboration with safe Git boundaries.

Tasks may start from a half-finished working tree. The dashboard never commits,
stages, stashes, or hard-resets user work. Instead it records Git tree objects
through a temporary index and reviews exact tree-to-tree changes.
"""
from __future__ import annotations

import asyncio
import copy
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Awaitable, Callable

from agents import AgentResult, BaseAgent, build_agents


HERE = os.path.dirname(__file__)
TASKS_DIR = os.path.join(HERE, "tasks")
SCHEMA_VERSION = 3
AGENT_NAMES = ("Claude", "Codex")
ROLE_NAMES = ("builder", "reviewer", "fixer")

# How many review→fix rounds a sub-task may burn before the loop stops churning and
# moves on. Cheap work barely warrants a second look; risky work earns more passes.
RISK_FIX_CAP = {"small": 1, "medium": 2, "large": 3}
MAX_ROUNDS_LIMIT = 200

# Optional async (agent_name, model) -> supported efforts (None = unknown). The server
# wires this to the live model catalog so a saved effort the CLI no longer accepts is
# dropped before launch instead of being passed while the UI shows "default".
EffortResolver = Callable[[str, "str | None"], Awaitable["list[str] | None"]]
EFFORT_RESOLVER: EffortResolver | None = None

# Design Gate phases. "work" remains the constructor default so persisted legacy
# tasks keep running; TaskManager starts a design pass for normal new tasks.
PHASE_WORK = "work"
PHASE_DESIGNING = "designing"
PHASE_AWAITING_DESIGN = "awaiting_design_approval"
DESIGN_PHASES = (PHASE_DESIGNING, PHASE_AWAITING_DESIGN)
ALL_PHASES = (PHASE_WORK, *DESIGN_PHASES)

# OS/editor metadata that must never register as a repository change. Exclude it
# from every working-tree snapshot so drift/checkpoint history reflects real work.
NOISE_PATHSPECS = (
    ":(exclude,glob)**/.DS_Store",
    ":(exclude,glob)**/Thumbs.db",
    ":(exclude,glob)**/desktop.ini",
    ":(exclude,glob)**/*.swp",
    ":(exclude,glob)**/*.swo",
    ":(exclude,glob)**/*~",
    ":(exclude,glob)**/.#*",
)

_REPO_LOCKS: dict[str, asyncio.Lock] = {}


def _now() -> float:
    return time.time()


def _new_stats() -> dict:
    return {
        "model": None,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "cost": None,
        "turns": 0,
    }


def _new_provider_state() -> dict:
    return {
        "status": "available",
        "retry_at": None,
        "error": None,
        "failures": 0,
        "pid": None,
        "last_success": None,
    }


@dataclass
class Message:
    author: str
    text: str
    ts: float = field(default_factory=_now)
    kind: str = "message"
    commit: str | None = None  # retained for schema-v1 compatibility
    id: int = 0                 # stable per-task sequence, for SSE reconnect dedup


class Task:
    def __init__(
        self,
        task_id: str,
        repo_path: str,
        instruction: str,
        *,
        initial_context: str = "",
        primary_agent: str = "Claude",
        reviewer_agent: str = "Codex",
        auto_mode: bool = False,
        max_rounds: int = 12,
        max_session_turns: int = 4,
        timeout_seconds: int = 1800,
        storage_root: str | None = None,
        allow_build_commands: bool = False,
    ):
        self.id = task_id
        self.repo_path = os.path.realpath(os.path.expanduser(repo_path))
        self.repo_root: str | None = None
        self.instruction = instruction.strip()
        self.initial_context = initial_context.strip()
        self.primary_agent = primary_agent if primary_agent in AGENT_NAMES else "Claude"
        self.reviewer_agent = reviewer_agent if reviewer_agent in AGENT_NAMES else "Codex"
        if self.reviewer_agent == self.primary_agent:
            self.reviewer_agent = "Codex" if self.primary_agent == "Claude" else "Claude"
        self.auto_mode = bool(auto_mode)
        self.max_rounds = max(1, min(int(max_rounds), MAX_ROUNDS_LIMIT))
        self.max_session_turns = max(1, min(int(max_session_turns), 20))
        self.timeout_seconds = max(30, min(int(timeout_seconds), 6 * 3600))
        # When on, build/test commands (npm, cargo, tests…) are allowed to run in
        # write-role turns; off by default so agents can't reach the network / shell.
        self.allow_build_commands = bool(allow_build_commands)

        # Defaults to PHASE_WORK for persisted legacy compatibility. TaskManager
        # starts the design gate for normal new tasks.
        self.phase = PHASE_WORK
        # Design Gate state (all read-only until a design turn runs).
        self.design_agent: str | None = None      # who produced the current design
        self.design_session: str | None = None     # CLI session of the design conversation (for cheap refine)
        self.design_session_agent: str | None = None  # which provider owns design_session
        self.design_text: str = ""                 # latest design output (Python-owned)
        self.design_digest: str | None = None      # sha256 of design_text
        self.repo_tree_at_design: str | None = None  # working-tree snapshot seen by design
        self.design_approved_digest: str | None = None  # digest the human approved
        self.design_feedback: str = ""             # reviewer feedback threaded into a redo
        self.implementation_base_tree: str | None = None  # tree bound at design approval
        self.design_needs_base_check = False       # recheck drift before the first build
        self.active_before_tree: str | None = None  # baseline of an in-flight turn (recovery)
        self.active_before_state: dict | None = None
        self.active_turn: dict | None = None
        self.pending_drift_note: str | None = None  # external-edit diff staged for the next builder turn
        self.open_findings: list = []              # reviewer findings awaiting a fixer turn
        self.fix_rounds = 0                        # consecutive fixer passes on the current findings
        self.max_fix_rounds = 3                    # cap review<->fix churn before blocking
        self.plan_tasks: list = []                 # approved DAG nodes (empty => single implicit task)
        self.proposed_tasks: list = []             # DAG parsed from the latest design, awaiting approval
        self.active_task_id: str | None = None     # id of the node currently being built
        self.protocol_retries = 0                  # consecutive reviewer turns with no clear decision
        self.last_review_tree: str | None = None   # tree the last NEEDS_FIX review judged
        self.session_gen: dict[str, int] = {name: 0 for name in AGENT_NAMES}  # bumped when model/session is reset
        self._msg_seq = 0                          # monotonic id source for messages
        self._shutting_down = False                # set during server shutdown, not user pause
        self.status = "idle"
        self.next_role = "builder"
        self.round = 0
        self.attempt = 0
        self.messages: list[Message] = []
        self.sessions: dict[str, str | None] = {name: None for name in AGENT_NAMES}
        self.session_turns: dict[str, int] = {name: 0 for name in AGENT_NAMES}
        self.models: dict[str, str | None] = {name: None for name in AGENT_NAMES}
        self.efforts: dict[str, str | None] = {name: None for name in AGENT_NAMES}
        self.stats: dict[str, dict] = {name: _new_stats() for name in AGENT_NAMES}
        self.provider_states: dict[str, dict] = {name: _new_provider_state() for name in AGENT_NAMES}
        self.checkpoints: list[dict] = []
        self.review_base_tree: str | None = None
        self.current_agent: str | None = None
        self.current_role: str | None = None
        self.current_pid: int | None = None
        self.last_agent: str | None = None
        self.last_role: str | None = None
        self.updated = _now()

        self._subscribers: list[asyncio.Queue] = []
        self._run_lock = asyncio.Lock()
        # Set to cut a quota wait short (e.g. the human cleared a provider's limit).
        self._wake = asyncio.Event()
        self._repo_git_dir: str | None = None
        root = storage_root or TASKS_DIR
        self.workdir = os.path.join(root, task_id)
        self.checkpoint_dir = os.path.join(self.workdir, "checkpoints")
        os.makedirs(self.checkpoint_dir, exist_ok=True)
        self._init_context_files()
        # Task dirs hold absolute repo paths, provider session ids, and full
        # conversation/patch history — private to this user. Lock them down and
        # migrate any pre-existing task files created before this hardening.
        self._harden_perms()
        self.agents: dict[str, BaseAgent] = build_agents(
            self.repo_path, timeout_seconds=self.timeout_seconds
        )

    @property
    def busy(self) -> bool:
        return self.status == "running"

    @property
    def in_design_gate(self) -> bool:
        return self.phase in DESIGN_PHASES

    @property
    def discussion_path(self) -> str:
        return os.path.join(self.workdir, "DISCUSSION.md")

    @property
    def context_path(self) -> str:
        return os.path.join(self.workdir, "CONTEXT.md")

    @property
    def state_path(self) -> str:
        return os.path.join(self.workdir, "state.json")

    @property
    def artifacts_dir(self) -> str:
        # Orchestration artifacts live under the task dir, never inside the target
        # repo, so they can't pollute or overwrite the user's own files.
        return os.path.join(self.workdir, "artifacts")

    @property
    def design_artifact_path(self) -> str:
        return os.path.join(self.artifacts_dir, "DESIGN.md")

    def _init_context_files(self) -> None:
        if not os.path.exists(self.context_path):
            with open(self.context_path, "w", encoding="utf-8") as handle:
                handle.write(f"# Goal\n\n{self.instruction}\n")
                if self.initial_context:
                    handle.write(f"\n# Initial conversation / current state\n\n{self.initial_context}\n")
        if not os.path.exists(self.discussion_path):
            with open(self.discussion_path, "w", encoding="utf-8") as handle:
                handle.write(f"# Task: {self.id}\n\n**Goal:** {self.instruction}\n\n---\n")

    def append_blackboard(self, author: str, text: str) -> None:
        compact = (text or "").strip()
        if len(compact) > 1800:
            compact = compact[-1800:]
        with open(self.discussion_path, "a", encoding="utf-8") as handle:
            handle.write(f"\n## {author} · attempt {self.attempt}\n\n{compact}\n")

    def _harden_perms(self) -> None:
        """Best-effort: task dirs 0700, task files 0600 (state, context, discussion,
        design, patches). Idempotent, so it also migrates existing tasks on load."""
        def _chmod(path: str, mode: int) -> None:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
        _chmod(self.workdir, 0o700)
        for root, dirs, files in os.walk(self.workdir):
            for d in dirs:
                _chmod(os.path.join(root, d), 0o700)
            for f in files:
                _chmod(os.path.join(root, f), 0o600)

    def _read_tail(self, path: str, limit: int) -> str:
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read()[-limit:]
        except OSError:
            return ""

    # ---- pub/sub ---------------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        if queue in self._subscribers:
            self._subscribers.remove(queue)

    def _emit(self, event: dict) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Activity events are expendable; state/messages remain on disk
                # and the browser can reconnect for a complete snapshot.
                pass

    def _add(self, message: Message) -> None:
        self._msg_seq += 1
        message.id = self._msg_seq
        self.messages.append(message)
        self.updated = message.ts
        self._emit({"type": "message", "message": asdict(message)})
        self._save()

    def _activity(self, author: str, kind: str, text: str) -> None:
        if text:
            self._emit({"type": "activity", "author": author, "kind": kind, "text": text})

    def _emit_state(self) -> None:
        self._emit({"type": "state", "state": self.state()})

    # ---- persistence -----------------------------------------------------
    def state(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": self.id,
            "repo_path": self.repo_path,
            "repo_root": self.repo_root,
            "instruction": self.instruction,
            "initial_context": self.initial_context,
            "phase": self.phase,
            "status": self.status,
            "next_role": self.next_role,
            "round": self.round,
            "attempt": self.attempt,
            "busy": self.busy,
            "auto_mode": self.auto_mode,
            "work_finished": self.work_finished,
            "auto_block_reason": self.auto_block_reason,
            "max_rounds": self.max_rounds,
            "max_session_turns": self.max_session_turns,
            "timeout_seconds": self.timeout_seconds,
            "allow_build_commands": self.allow_build_commands,
            "primary_agent": self.primary_agent,
            "reviewer_agent": self.reviewer_agent,
            "current_agent": self.current_agent,
            "current_role": self.current_role,
            "current_pid": self.current_pid,
            "last_agent": self.last_agent,
            "last_role": self.last_role,
            "agents": {
                name: {
                    "role": self.agents[name].role,
                    "available": self.agents[name].available,
                    "provider": self.provider_states[name],
                }
                for name in AGENT_NAMES
            },
            "stats": self.stats,
            "models": self.models,
            "efforts": self.efforts,
            "messages": [asdict(message) for message in self.messages],
            "checkpoints": self.checkpoints,
            "review_base_tree": self.review_base_tree,
            "in_design_gate": self.in_design_gate,
            "design_agent": self.design_agent,
            "design_session": self.design_session,
            "design_session_agent": self.design_session_agent,
            "design_text": self.design_text,
            "design_digest": self.design_digest,
            "design_approved_digest": self.design_approved_digest,
            "repo_tree_at_design": self.repo_tree_at_design,
            "design_feedback": self.design_feedback,
            "implementation_base_tree": self.implementation_base_tree,
            "design_needs_base_check": self.design_needs_base_check,
            "active_before_tree": self.active_before_tree,
            "active_before_state": self.active_before_state,
            "active_turn": self.active_turn,
            "pending_drift_note": self.pending_drift_note,
            "open_findings": self.open_findings,
            "fix_rounds": self.fix_rounds,
            "plan_tasks": self.plan_tasks,
            "proposed_tasks": self.proposed_tasks,
            "active_task_id": self.active_task_id,
            "protocol_retries": self.protocol_retries,
            "last_review_tree": self.last_review_tree,
        }

    def _persisted(self) -> dict:
        data = self.state()
        data.update({
            "sessions": self.sessions,
            "session_turns": self.session_turns,
            "provider_states": self.provider_states,
            "updated": _now(),
        })
        data.pop("agents", None)
        data.pop("busy", None)
        return data

    def _save(self) -> None:
        os.makedirs(self.workdir, exist_ok=True)
        temp_path = self.state_path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(self._persisted(), handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, self.state_path)
        for path, mode in ((self.workdir, 0o700), (self.state_path, 0o600)):
            try:
                os.chmod(path, mode)
            except OSError:
                pass

    def apply_state(self, data: dict) -> None:
        self.repo_root = data.get("repo_root")
        # Unknown/legacy phase values (e.g. schema-v1 "work") fall back to the
        # normal loop, so a task saved before the Design Gate keeps running.
        self.phase = data.get("phase", PHASE_WORK)
        if self.phase not in ALL_PHASES:
            self.phase = PHASE_WORK
        self.design_agent = data.get("design_agent")
        self.design_session = data.get("design_session")
        self.design_session_agent = data.get("design_session_agent")
        self.design_text = data.get("design_text", "")
        self.design_digest = data.get("design_digest")
        self.design_approved_digest = data.get("design_approved_digest")
        self.repo_tree_at_design = data.get("repo_tree_at_design")
        self.design_feedback = data.get("design_feedback", "")
        self.implementation_base_tree = data.get("implementation_base_tree")
        self.design_needs_base_check = bool(data.get("design_needs_base_check", False))
        self.active_before_tree = data.get("active_before_tree")
        self.active_before_state = data.get("active_before_state")
        self.active_turn = data.get("active_turn")
        self.pending_drift_note = data.get("pending_drift_note")
        self.open_findings = data.get("open_findings") or []
        self.fix_rounds = int(data.get("fix_rounds", 0))
        self.plan_tasks = data.get("plan_tasks") or []
        self.proposed_tasks = data.get("proposed_tasks") or []
        self.active_task_id = data.get("active_task_id")
        self.protocol_retries = int(data.get("protocol_retries", 0))
        self.last_review_tree = data.get("last_review_tree")
        loaded_status = data.get("status", "idle")
        self.status = "idle" if loaded_status == "running" else loaded_status
        self.next_role = data.get("next_role", "builder")
        if self.next_role not in ROLE_NAMES:
            self.next_role = "builder"
        self.round = int(data.get("round", 0))
        self.attempt = int(data.get("attempt", self.round))
        self.auto_mode = bool(data.get("auto_mode", False))
        self.max_rounds = int(data.get("max_rounds", self.max_rounds))
        self.max_session_turns = int(data.get("max_session_turns", self.max_session_turns))
        self.timeout_seconds = int(data.get("timeout_seconds", self.timeout_seconds))
        self.allow_build_commands = bool(data.get("allow_build_commands", self.allow_build_commands))
        self.primary_agent = data.get("primary_agent", self.primary_agent)
        self.reviewer_agent = data.get("reviewer_agent", self.reviewer_agent)
        self.sessions.update(data.get("sessions", {}))
        self.session_turns.update(data.get("session_turns", {}))
        self.models.update(data.get("models", {}))
        self.efforts.update(data.get("efforts", {}))
        self.last_agent = data.get("last_agent")
        self.last_role = data.get("last_role")
        self.review_base_tree = data.get("review_base_tree")

        for name, raw in (data.get("stats") or {}).items():
            if name not in self.stats:
                continue
            migrated = _new_stats()
            migrated.update(raw)
            # Schema v1 called cumulative input `tokens_in`.
            if "input_tokens" not in raw:
                migrated["input_tokens"] = int(raw.get("tokens_in", 0) or 0)
            if "output_tokens" not in raw:
                migrated["output_tokens"] = int(raw.get("tokens_out", 0) or 0)
            migrated.pop("tokens_in", None)
            migrated.pop("tokens_out", None)
            migrated.pop("ctx_used", None)
            migrated.pop("ctx_window", None)
            self.stats[name] = migrated

        for name, raw in (data.get("provider_states") or {}).items():
            if name in self.provider_states:
                self.provider_states[name].update(raw)
                self.provider_states[name]["pid"] = None

        checkpoints = data.get("checkpoints", [])
        self.checkpoints = []
        for checkpoint in checkpoints:
            if isinstance(checkpoint, dict):
                self.checkpoints.append(checkpoint)
            else:
                self.checkpoints.append({"legacy_commit": checkpoint, "changed": True, "revertible": False})
        self.messages = [Message(**message) for message in data.get("messages", [])]
        self.updated = float(data.get("updated", _now()))
        if loaded_status == "running":
            self.messages.append(Message("system", "Server restarted during a turn; task recovered at last durable boundary.", kind="status"))
        # Renumber into a dense, unique id sequence so SSE-reconnect dedup is reliable
        # even for tasks saved before message ids existed.
        for index, message in enumerate(self.messages, start=1):
            message.id = index
        self._msg_seq = len(self.messages)

    # ---- Git snapshots ---------------------------------------------------
    async def _git(self, *args: str, env: dict[str, str] | None = None, timeout: int = 60) -> tuple[int, str]:
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=self.repo_root or self.repo_path,
            env=merged_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, "git command timed out"
        return proc.returncode or 0, output.decode(errors="replace").strip()

    async def _git_raw(self, *args: str, timeout: int = 60) -> tuple[int, bytes, str]:
        """Run git and return stdout byte-for-byte (patches must not be stripped,
        re-encoded, or mixed with stderr — any of those corrupts `git apply`)."""
        proc = await asyncio.create_subprocess_exec(
            "git", *args,
            cwd=self.repo_root or self.repo_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return 124, b"", "git command timed out"
        return proc.returncode or 0, out, err.decode(errors="replace").strip()

    async def initialize_repo(self) -> None:
        code, root = await self._git("rev-parse", "--show-toplevel")
        if code != 0:
            raise RuntimeError("The selected path must be inside a Git repository.")
        canonical = os.path.realpath(root)
        if not self._repo_git_dir or self.repo_root != canonical:
            code, git_dir = await self._git("rev-parse", "--absolute-git-dir")
            if code != 0:
                raise RuntimeError(f"Cannot locate repository lock directory: {git_dir}")
            self._repo_git_dir = git_dir
        if self.repo_root != canonical:
            self.repo_root = canonical
            self.repo_path = canonical
            self.agents = build_agents(canonical, timeout_seconds=self.timeout_seconds)
        if not self.review_base_tree:
            code, tree = await self._git("rev-parse", "HEAD^{tree}")
            if code != 0:
                raise RuntimeError(f"Cannot read Git HEAD: {tree}")
            # First review includes work that already existed before the task.
            self.review_base_tree = tree
        self._save()

    @asynccontextmanager
    async def _repo_guard(self):
        """Serialize turns across servers, retaining the lock in live CLI children.

        Closing the parent's descriptor does not unlock a descriptor inherited by
        an agent. A hard server crash therefore cannot let a restarted server
        modify the same worktree while the old agent is still alive.
        """
        if not self._repo_git_dir:
            raise RuntimeError("Initialize the repository before locking it.")
        lock = _REPO_LOCKS.setdefault(self.repo_root or self.repo_path, asyncio.Lock())
        async with lock:
            fd = os.open(os.path.join(self._repo_git_dir, "agentic-control.lock"),
                         os.O_RDWR | os.O_CREAT, 0o600)
            try:
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.1)
                for agent in self.agents.values():
                    agent._repo_lock_fd = fd
                yield
            finally:
                for agent in self.agents.values():
                    if getattr(agent, "_repo_lock_fd", None) == fd:
                        agent._repo_lock_fd = None
                # Do not explicitly LOCK_UN: the child shares this open file
                # description and must keep owning it if it outlives the server.
                os.close(fd)

    def _execution_state(self) -> dict:
        """Progress paired with a filesystem checkpoint; usage remains cumulative."""
        return copy.deepcopy({
            "plan_tasks": self.plan_tasks,
            "active_task_id": self.active_task_id,
            "next_role": self.next_role,
            "open_findings": self.open_findings,
            "fix_rounds": self.fix_rounds,
            "protocol_retries": self.protocol_retries,
            "last_review_tree": self.last_review_tree,
            "review_base_tree": self.review_base_tree,
            "last_agent": self.last_agent,
            "last_role": self.last_role,
            "pending_drift_note": self.pending_drift_note,
            "implementation_base_tree": self.implementation_base_tree,
            "design_needs_base_check": self.design_needs_base_check,
        })

    async def _snapshot_tree(self) -> str:
        fd, index_path = tempfile.mkstemp(prefix="agentic-index-", dir=self.workdir)
        os.close(fd)
        os.unlink(index_path)
        env = {"GIT_INDEX_FILE": index_path}
        try:
            code, output = await self._git("read-tree", "HEAD", env=env)
            if code != 0:
                raise RuntimeError(f"Cannot initialize snapshot index: {output}")
            code, output = await self._git("add", "-A", "--", ".", *NOISE_PATHSPECS, env=env)
            if code != 0:
                raise RuntimeError(f"Cannot snapshot working tree: {output}")
            code, tree = await self._git("write-tree", env=env)
            if code != 0:
                raise RuntimeError(f"Cannot write snapshot tree: {tree}")
            return tree
        finally:
            try:
                os.unlink(index_path)
            except OSError:
                pass

    async def _record_checkpoint(
        self, agent_name: str, role: str, before_tree: str, after_tree: str,
        patch_name: str | None = None,
        before_state: dict | None = None,
    ) -> dict:
        changed = before_tree != after_tree
        checkpoint = {
            "round": self.round,
            "attempt": self.attempt,
            "agent": agent_name,
            "role": role,
            "before_tree": before_tree,
            "after_tree": after_tree,
            "changed": changed,
            "ts": _now(),
            "revertible": changed,
            "patch": None,
            "before_state": copy.deepcopy(before_state),
        }
        if changed:
            code, patch, err = await self._git_raw("diff", "--binary", before_tree, after_tree, "--")
            if code == 0:
                patch_path = os.path.join(self.checkpoint_dir, patch_name or f"attempt-{self.attempt}.patch")
                with open(patch_path, "wb") as handle:
                    handle.write(patch)
                try:
                    os.chmod(patch_path, 0o600)
                except OSError:
                    pass
                checkpoint["patch"] = os.path.relpath(patch_path, self.workdir)
            else:
                raise RuntimeError(f"Cannot save checkpoint patch: {err}")
        self.checkpoints.append(checkpoint)
        return checkpoint

    async def _absorb_external_drift(self, base_tree: str, current_tree: str, when: str) -> bool:
        """Treat an external working-tree edit as context, not a fatal error.

        Rather than revoking the design and killing the run when someone edits
        files outside the loop, capture the drift as a git-safe (reversible)
        checkpoint, re-anchor the build baseline to the current tree, and stage a
        note so the next builder turn actually *looks at* the change and works
        from it. Returns True if drift was absorbed.
        """
        if not base_tree or base_tree == current_tree:
            return False
        await self._record_checkpoint(
            "external", "external", base_tree, current_tree,
            patch_name=f"external-{len(self.checkpoints)}.patch",
        )
        code, stat = await self._git("diff", "--stat", base_tree, current_tree, "--")
        summary = stat.strip() if code == 0 and stat.strip() else "(diff stat unavailable)"
        self.pending_drift_note = (
            f"The working tree was edited outside the loop {when}. Treat these edits as "
            f"intentional and build on top of them — do not revert or ignore them.\n"
            f"Files changed since the plan was anchored:\n{summary[-1500:]}\n"
            f"Inspect the exact change with: git diff {base_tree} {current_tree} --"
        )
        self.implementation_base_tree = current_tree
        self._add(Message(
            "system",
            f"Working tree changed externally {when}; absorbed as a safe checkpoint and "
            "continuing — the builder will review and account for it.",
            kind="checkpoint",
        ))
        return True

    async def revert_last(self) -> tuple[bool, str]:
        async with self._run_lock:
            if self.busy:
                return False, "Cannot revert while an agent is running."
            await self.initialize_repo()
            async with self._repo_guard():
                target_index = next(
                    (i for i in range(len(self.checkpoints) - 1, -1, -1)
                     if self.checkpoints[i].get("changed")),
                    None,
                )
                if target_index is None:
                    return False, "No changed checkpoint to revert."
                checkpoint = self.checkpoints[target_index]
                if not checkpoint.get("revertible") or not checkpoint.get("patch"):
                    return False, "This legacy checkpoint cannot be safely reverted."
                before_state = checkpoint.get("before_state")
                if self.plan_active and not before_state:
                    return False, "This checkpoint predates plan recovery; cannot safely restore DAG progress."
                current_tree = await self._snapshot_tree()
                if current_tree != checkpoint.get("after_tree"):
                    return False, "Working tree changed after the checkpoint; refusing to overwrite newer work."
                patch_path = os.path.join(self.workdir, checkpoint["patch"])
                code, output = await self._git("apply", "--check", "--reverse", "--binary", patch_path)
                if code != 0:
                    return False, f"Reverse patch validation failed: {output}"
                code, output = await self._git("apply", "--reverse", "--binary", patch_path)
                if code != 0:
                    return False, f"Revert failed: {output}"
                self.checkpoints = self.checkpoints[:target_index]
                if before_state:
                    for key in self._execution_state():
                        if key in before_state:
                            setattr(self, key, copy.deepcopy(before_state[key]))
                else:
                    self.next_role = checkpoint.get("role", "builder")
                    self.review_base_tree = checkpoint.get("before_tree")
                    self.open_findings = []
                    self.fix_rounds = 0
                    self.protocol_retries = 0
                    self.last_review_tree = None
                self.sessions = {name: None for name in AGENT_NAMES}
                self.session_turns = {name: 0 for name in AGENT_NAMES}
                self.auto_mode = False
                self.status = (before_state or {}).get("status") or "idle"
                self._add(Message("system", f"Safely reverted {checkpoint.get('agent')} attempt {checkpoint.get('attempt')}", kind="checkpoint"))
                return True, "Reverted."

    # ---- prompts and turns -----------------------------------------------
    def _preferred_for_role(self, role: str) -> str:
        # builder and fixer are the writing roles (primary side); reviewer is the
        # independent checker. In auto mode the loop enforces reviewer != writer.
        return self.reviewer_agent if role == "reviewer" else self.primary_agent

    def _other_agent(self, name: str) -> str:
        return "Codex" if name == "Claude" else "Claude"

    def _refresh_provider(self, name: str) -> None:
        state = self.provider_states[name]
        retry_at = state.get("retry_at")
        if state.get("status") in ("rate_limited", "transient", "timeout") and retry_at and retry_at <= _now():
            state.update({"status": "available", "retry_at": None, "error": None})

    def eligible_agents(self, role: str, excluded: set[str] | None = None) -> list[str]:
        excluded = excluded or set()
        preferred = self._preferred_for_role(role)
        order = [preferred, self._other_agent(preferred)]
        result: list[str] = []
        for name in order:
            self._refresh_provider(name)
            state = self.provider_states[name]
            if name in excluded or not self.agents[name].available:
                continue
            if state.get("status") in ("available", "running"):
                result.append(name)
        return result

    def earliest_retry(self) -> float | None:
        retries = [
            float(state["retry_at"])
            for state in self.provider_states.values()
            if state.get("retry_at")
        ]
        return min(retries) if retries else None

    def _build_prompt(
        self,
        agent_name: str,
        role: str,
        before_tree: str,
        has_session: bool,
        extra: str | None,
    ) -> str:
        goal = self.instruction
        design_contract = self._approved_design_contract()
        notes = self._read_tail(self.discussion_path, 3500)
        initial = ""
        if not has_session:
            context = self._read_tail(self.context_path, 6000)
            if context.strip():
                initial = f"Initial conversation and starting state:\n<<<CONTEXT\n{context}\nCONTEXT\n\n"
        fallback = ""
        preferred = self._preferred_for_role(role)
        if agent_name != preferred:
            fallback = f"You are substituting for {preferred}, which is currently unavailable. "

        subtask = ""
        node = self._current_node()
        if node:
            subtask = (
                f"Overall goal: {goal}\n"
                f"CURRENT SUB-TASK [{node['id']} · risk {node['risk']}]: {node['title']}\n"
                "Work ONLY on this sub-task; other sub-tasks in the plan are handled in "
                "separate turns. Do not implement them here.\n"
            )
        if self.allow_build_commands:
            validation = (
                "Build/test commands are enabled for this task. Install missing dependencies when needed, "
                "then run the project's relevant typecheck/build/tests before handing off, and report the "
                "exact commands and results.\n"
            )
        else:
            validation = (
                "Build/install commands are disabled for this task; do not retry them. Validate by reading "
                "the code, and state plainly in your summary what could NOT be compiled or tested.\n"
            )
        common = (
            (subtask or f"Task: {goal}\n") +
            f"{fallback}The repository may already contain half-finished work; preserve and continue it.\n"
            "Do not commit, reset, stash, switch branches, or rewrite Git history. "
            "Make only task-related edits.\n" + validation +
            "Run every command in the foreground and wait for it to finish. Never start a background "
            "command or end your turn waiting for a notification: this turn ends when you stop, and "
            "nothing will resume it.\n"
        )
        if role == "builder":
            role_prompt = (
                "Role: BUILDER. Inspect the current repository and implement the next coherent chunk. "
                "If the task is already partly complete, verify what exists before changing it. "
                "Hand the result to the reviewer; do not merely propose an idea unless the user asked for design only.\n"
                "End with `AGENTIC_DECISION: READY_FOR_REVIEW` or `AGENTIC_DECISION: BLOCKED`.\n"
            )
        elif role == "fixer":
            base = self.review_base_tree or before_tree
            findings_block = self._render_findings_for_prompt()
            role_prompt = (
                "Role: FIXER. A reviewer found problems in the accumulated change; fix exactly those, "
                "and only those — do not start unrelated work.\n"
                f"Context diff: git diff {base} {before_tree} --\n"
                f"Findings to resolve:\n{findings_block}\n"
                "Address every open finding. When all are resolved and validated, end with "
                "`AGENTIC_DECISION: FIXED`; if one genuinely needs a human, end with `AGENTIC_DECISION: BLOCKED`.\n"
            )
        else:
            base = self.review_base_tree or before_tree
            role_prompt = (
                "Role: REVIEWER. Independently review the exact accumulated change.\n"
                f"Review with: git diff {base} {before_tree} --\n"
                "Check correctness, regressions, tests, security, and whether the user's actual goal is satisfied.\n"
                "You MAY directly fix only TRIVIAL issues (typos, formatting, obvious imports). For anything "
                "involving logic or behavior, do NOT edit — record it as a finding for the fixer instead.\n"
                "List problems under an `AGENTIC_FINDINGS:` header, one per line as "
                "`- [low|medium|high|critical] path/to/file: what's wrong` (write `none` if there are none).\n"
                "Then end with exactly one decision: `AGENTIC_DECISION: REVIEW_PASS` if the change is correct and "
                "complete (only trivial or no edits by you); `AGENTIC_DECISION: NEEDS_FIX` if you filed findings for "
                "the fixer; `AGENTIC_DECISION: BLOCKED` if human input is essential.\n"
                "If you made any edit beyond trivial, you must choose NEEDS_FIX, not REVIEW_PASS.\n"
            )
        handoff = f"Recent compact handoffs:\n<<<HANDOFF\n{notes}\nHANDOFF\n\n" if notes.strip() else ""
        user_extra = f"Additional user instruction for this turn: {extra}\n" if extra else ""
        return (
            initial + design_contract + handoff + common + role_prompt + user_extra +
            "Also end with one `AGENTIC_SUMMARY:` line containing a concise handoff for the other agent."
        )

    def _approved_design_contract(self) -> str:
        """Return the exact human-approved design as an authoritative prompt block.

        The design lives in Python-owned task state (and is mirrored to DESIGN.md),
        so agents receive it even though their filesystem sandbox is rooted at the
        target repository. Never continue on a changed or partially restored design:
        the approval digest binds the exact text the human reviewed.
        """
        approved = self.design_approved_digest
        if not approved:
            return ""
        actual = hashlib.sha256(self.design_text.encode("utf-8")).hexdigest()
        if not self.design_text.strip() or self.design_digest != approved or actual != approved:
            raise ValueError(
                "Approved design integrity check failed; the saved design no longer "
                "matches the version the human approved. Re-run the design gate."
            )
        return (
            "APPROVED DESIGN CONTRACT "
            f"(SHA-256 {approved}):\n"
            "The complete design below is the human-approved implementation contract. "
            "It overrides stale assumptions from any resumed CLI session. Builders and "
            "fixers must implement within it; reviewers must explicitly verify the diff "
            "against it. Do not silently change the architecture or omit its requirements. "
            "If the current sub-task cannot satisfy the contract, return BLOCKED.\n"
            "<<<APPROVED_DESIGN\n"
            f"{self.design_text.strip()}\n"
            "APPROVED_DESIGN\n\n"
        )

    @staticmethod
    def _parse_plan_tasks(text: str) -> list:
        """Parse the design's ``AGENTIC_TASKS:`` block into DAG nodes, verbatim.

        Each task line looks like::

            - t1 [small] deps=() : Scaffold the config loader
            - t2 [medium] deps=(t1) : Wire the /health endpoint

        This preserves exactly what the model wrote — duplicates and unknown-id
        dependencies are kept, NOT silently dropped, so ``_validate_plan`` can
        reject a malformed plan instead of quietly weakening the intended order.
        """
        line_re = re.compile(
            r"(?im)^\s*[-*]\s*(?P<id>[A-Za-z0-9_]+)\s*"
            r"\[(?P<risk>small|medium|large)\]\s*"
            r"(?:deps\s*=\s*\((?P<deps>[^)]*)\))?\s*:\s*(?P<title>.+?)\s*$"
        )
        tasks: list = []
        for m in line_re.finditer(text or ""):
            raw_deps = [d.strip() for d in re.split(r"[,\s]+", m.group("deps") or "") if d.strip()]
            tasks.append({
                "id": m.group("id"),
                "title": m.group("title").strip(),
                "risk": m.group("risk").lower(),
                "deps": raw_deps,
                "status": "pending",
                "findings": [],
                "fix_rounds": 0,
            })
        return tasks

    @staticmethod
    def _plan_block_present(text: str) -> bool:
        return re.search(r"(?im)^\s*AGENTIC_TASKS\s*:", text or "") is not None

    @staticmethod
    def _validate_plan(tasks: list) -> tuple[bool, str]:
        """Reject a DAG that can't be scheduled: no tasks, duplicate ids, unknown or
        self dependencies, no dependency-free root, or a dependency cycle."""
        if not tasks:
            return False, "no task lines could be parsed from the AGENTIC_TASKS block"
        ids = [t["id"] for t in tasks]
        if len(set(ids)) != len(ids):
            dup = sorted({i for i in ids if ids.count(i) > 1})
            return False, f"duplicate sub-task id(s): {', '.join(dup)}"
        idset = set(ids)
        for t in tasks:
            for d in t["deps"]:
                if d == t["id"]:
                    return False, f"sub-task {t['id']} depends on itself"
                if d not in idset:
                    return False, f"sub-task {t['id']} depends on unknown id '{d}'"
        # Kahn's algorithm: a cycle leaves nodes unprocessed.
        indeg = {t["id"]: len(t["deps"]) for t in tasks}
        adj: dict[str, list[str]] = {t["id"]: [] for t in tasks}
        for t in tasks:
            for d in t["deps"]:
                adj[d].append(t["id"])
        queue = [i for i, dg in indeg.items() if dg == 0]
        if not queue:
            return False, "no root sub-task — every sub-task has a dependency (cyclic plan)"
        processed = 0
        while queue:
            n = queue.pop()
            processed += 1
            for m in adj[n]:
                indeg[m] -= 1
                if indeg[m] == 0:
                    queue.append(m)
        if processed != len(tasks):
            return False, "dependency cycle detected among sub-tasks"
        return True, ""

    @property
    def plan_active(self) -> bool:
        return bool(self.plan_tasks)

    @property
    def work_finished(self) -> bool:
        """Nothing left for Auto Run: every sub-task is done, or a plan-less task completed.
        A follow-up chat message does not reopen a finished plan; reopening a sub-task does."""
        if self.plan_active:
            return all(t["status"] == "done" for t in self.plan_tasks)
        return self.status == "completed"

    @property
    def auto_block_reason(self) -> str | None:
        """Why Auto Run must not start, or None. Starting with nothing runnable would only
        pay for a reviewer turn (which can write) before landing back where it began."""
        if self.work_finished:
            return "All work is complete; reopen a sub-task before running auto mode again."
        if self.plan_active and not self._current_node() and not self._ready_nodes():
            return "No sub-task can run; reopen a blocked sub-task first."
        return None

    def _begin_follow_up(self, request: str, tree: str) -> None:
        """Open new work on a finished (or halted) task from a human request.

        The request is built from the tree as it stands now, so the reviewer later
        diffs only this follow-up — not an empty range, and not old accepted work.
        """
        title = " ".join(request.split())[:160]
        self.review_base_tree = tree
        self.last_review_tree = None
        self.open_findings = []
        self.fix_rounds = 0
        self.protocol_retries = 0
        self.next_role = "builder"
        label = "Follow-up"
        if self.plan_active:
            taken = {t["id"] for t in self.plan_tasks}
            number = 1
            while f"f{number}" in taken:
                number += 1
            node = {"id": f"f{number}", "title": title, "risk": "medium", "deps": [],
                    "status": "active", "findings": [], "fix_rounds": 0}
            self.plan_tasks.append(node)
            self.active_task_id = node["id"]
            label = f"Follow-up {node['id']}"
        self._add(Message("system", f"▶ {label} — {title} [builder → review]", kind="status"))

    def _node(self, tid: str | None) -> dict | None:
        return next((t for t in self.plan_tasks if t["id"] == tid), None)

    def _current_node(self) -> dict | None:
        return self._node(self.active_task_id)

    def _fix_cap(self) -> int:
        """Max review→fix rounds for the current sub-task, by its risk. Falls back to
        the flat ``max_fix_rounds`` for a single implicit task (no DAG node)."""
        node = self._current_node()
        if node:
            return RISK_FIX_CAP.get(node.get("risk"), 2)
        return self.max_fix_rounds

    def _ready_nodes(self) -> list:
        done = {t["id"] for t in self.plan_tasks if t["status"] == "done"}
        return [t for t in self.plan_tasks
                if t["status"] == "pending" and all(d in done for d in t["deps"])]

    def _settle_node(self, outcome: str) -> None:
        """Record the current node's outcome and advance to the next ready node.

        ``outcome`` is ``"done"`` or ``"blocked"``. A blocked node does not stop the
        whole plan — the scheduler moves to the next node whose deps are satisfied.
        The plan finishes (completed) only when every node is done, and halts
        (blocked) when nodes remain but none are runnable.
        """
        node = self._current_node()
        if node:
            node["status"] = outcome
            node["findings"] = list(self.open_findings)
            node["fix_rounds"] = self.fix_rounds
        ready = self._ready_nodes()
        if ready:
            nxt = ready[0]
            nxt["status"] = "active"
            self.active_task_id = nxt["id"]
            self.next_role = "builder"
            self.open_findings = []
            self.fix_rounds = 0
            self.status = "idle"
            self._add(Message("system", f"▶ Sub-task {nxt['id']} — {nxt['title']} [{nxt['risk']}]", kind="status"))
        else:
            self.active_task_id = None
            stuck = [t for t in self.plan_tasks if t["status"] in ("pending", "blocked")]
            if stuck:
                self.status = "blocked"
                self.auto_mode = False
                self._add(Message("system", f"Plan halted: {len(stuck)} sub-task(s) blocked or unreachable — needs a human.", kind="error"))
            else:
                self.status = "completed"
                self.auto_mode = False
                self._add(Message("system", "All plan sub-tasks complete.", kind="status"))

    def set_task_risk(self, node_id: str, risk: str) -> tuple[bool, str]:
        """Human override of a sub-task's risk (proposed or live plan)."""
        risk = (risk or "").strip().lower()
        if risk not in ("small", "medium", "large"):
            return False, "risk must be small, medium, or large"
        for pool in (self.plan_tasks, self.proposed_tasks):
            node = next((t for t in pool if t["id"] == node_id), None)
            if node:
                node["risk"] = risk
                self._save()
                self._emit_state()
                return True, f"{node_id} risk set to {risk}"
        return False, f"no sub-task {node_id!r}"

    async def skip_task_node(self, node_id: str) -> tuple[bool, str]:
        """Human skip: mark a sub-task blocked and let the scheduler move on."""
        async with self._run_lock:
            if self.busy:
                return False, "Cannot skip a sub-task while a turn is running."
            node = self._node(node_id)
            if not node:
                return False, f"no sub-task {node_id!r}"
            if node["status"] == "done":
                return False, "that sub-task is already done"
            self._add(Message("You", f"Skipped sub-task {node_id} — {node['title']}", kind="status"))
            if self.active_task_id == node_id:
                self._settle_node("blocked")          # settle the active node, advance
            elif self.active_task_id:
                node["status"] = "blocked"             # a future node; leave the active one alone
            else:
                node["status"] = "blocked"             # plan idle/halted — try to resume
                self._settle_node("blocked")
            self._save()
            self._emit_state()
            return True, f"skipped {node_id}"

    async def force_advance_node(self) -> tuple[bool, str]:
        """Human override: accept the active sub-task as done right now (e.g. after the
        first build) and move to the next one, skipping any remaining review/fix."""
        async with self._run_lock:
            if self.busy:
                return False, "Cannot advance while a turn is running."
            if not self.plan_active or not self.active_task_id:
                return False, "No active sub-task to advance."
            node = self._current_node()
            await self.initialize_repo()
            async with self._repo_guard():
                # Anchor the next sub-task's review baseline at the accepted tree.
                self.review_base_tree = await self._snapshot_tree()
            self._add(Message("You", f"Accepted sub-task {node['id']} — {node['title']} as-is and moved on.", kind="status"))
            self._settle_node("done")
            self._save()
            self._emit_state()
            return True, f"advanced past {node['id']}"

    async def reactivate_node(self, node_id: str) -> tuple[bool, str]:
        """Human override: jump back to a done/blocked sub-task and redo it. It becomes
        the active node (builder next); whatever was active is returned to pending."""
        async with self._run_lock:
            if self.busy:
                return False, "Cannot change the plan while a turn is running."
            node = self._node(node_id)
            if not node:
                return False, f"no sub-task {node_id!r}"
            if node["status"] == "active":
                return False, "that sub-task is already active."
            await self.initialize_repo()
            async with self._repo_guard():
                self.review_base_tree = await self._snapshot_tree()
            current = self._current_node()
            if current and current["id"] != node_id:
                current["status"] = "pending"      # only one node is active at a time
            node["status"] = "active"
            node["fix_rounds"] = 0
            self.active_task_id = node_id
            self.next_role = "builder"
            self.open_findings = []
            self.fix_rounds = 0
            if self.status in ("completed", "blocked", "error", "paused"):
                self.status = "idle"
            self._add(Message("You", f"Reopened sub-task {node_id} — {node['title']} to redo it.", kind="status"))
            self._save()
            self._emit_state()
            return True, f"reactivated {node_id}"

    def _skip_unchanged_review(self, tree: str) -> AgentResult:
        """Don't pay for a reviewer turn on the exact tree it already rejected.

        After a duplicate review the findings still stand, so route to the fixer.
        If the fixer itself left the tree unchanged, another round would just
        ping-pong: end this stage as blocked through the normal node path, so
        independent sub-tasks can still run.
        """
        self.attempt -= 1
        if self.last_role == "fixer":
            self._add(Message("system", "The fixer made no changes since the last review, so the "
                              "open findings still stand; marking this sub-task blocked for a human "
                              "(redo, accept, or skip).", kind="error"))
            self._finish_stage("blocked", tree)
        else:
            self._add(Message("system", "Nothing changed since the last review; skipping a duplicate "
                              "review and sending its findings to the fixer.", kind="status"))
            self.next_role = "fixer"
            self.status = "idle"
        self._save()
        if self.status == "blocked":
            return AgentResult(ok=False, error="fixer made no changes", failure_kind="fatal")
        return AgentResult(ok=True)

    def _finish_stage(self, outcome: str, after_tree: str | None = None) -> None:
        """Terminal outcome of a build/review stage: advance the DAG if one is
        active, otherwise finish the whole task (single-implicit-task mode).

        The review baseline advances ONLY here — when a stage terminates — so the
        builder -> reviewer -> fixer -> reviewer cycle within one node keeps diffing
        against the node's starting tree (never a base==head empty diff), and the
        next node/task starts reviewing from the tree this stage left behind.
        """
        if after_tree is not None:
            self.review_base_tree = after_tree
        self.last_review_tree = None
        if self.plan_active:
            self._settle_node(outcome)
        else:
            self.status = "completed" if outcome == "done" else "blocked"
            self.auto_mode = False

    def _render_findings_for_prompt(self) -> str:
        open_items = [f for f in self.open_findings if f.get("status") == "open"]
        if not open_items:
            return "  (no open findings recorded)"
        return "\n".join(
            f"  - [{f.get('severity', '?')}] {f.get('file', '?')}: {f.get('note', '')}"
            for f in open_items
        )

    def _summary_from_result(self, result: AgentResult) -> str:
        text = result.text or "(no textual output)"
        for line in reversed(text.splitlines()):
            if line.strip().upper().startswith("AGENTIC_SUMMARY:"):
                return line.split(":", 1)[1].strip()[:1600]
        return text[-1600:]

    def _update_stats(self, agent_name: str, result: AgentResult) -> None:
        stats = self.stats.setdefault(agent_name, _new_stats())
        usage = result.usage
        stats["model"] = result.model or stats.get("model")
        stats["input_tokens"] += usage.input_tokens
        stats["cached_input_tokens"] += usage.cached_input_tokens
        stats["cache_write_input_tokens"] += usage.cache_write_input_tokens
        stats["output_tokens"] += usage.output_tokens
        stats["reasoning_tokens"] += usage.reasoning_tokens
        stats["turns"] += 1
        if result.cost is not None:
            stats["cost"] = (stats.get("cost") or 0.0) + result.cost
        self._emit({"type": "stats", "stats": self.stats})

    def _mark_provider_failure(self, name: str, result: AgentResult) -> None:
        state = self.provider_states[name]
        kind = result.failure_kind or "fatal"
        state.update({
            "status": "rate_limited" if kind == "rate_limit" else kind,
            "retry_at": result.retry_at,
            "error": (result.error or "unknown error")[-1200:],
            "failures": int(state.get("failures", 0)) + 1,
            "pid": None,
        })

    def _mark_provider_success(self, name: str) -> None:
        self.provider_states[name].update({
            "status": "available", "retry_at": None, "error": None,
            "pid": None, "last_success": _now(),
        })

    async def _recover_active_before_tree(self) -> None:
        """Checkpoint edits left by a turn interrupted mid-write (cancel / restart).

        ``active_before_tree`` is the baseline the interrupted turn started from; if the
        current tree differs, that diff is the turn's un-checkpointed work — capture it
        so it stays independently revertible instead of silently becoming the next
        turn's baseline. Caller must hold ``_run_lock``.
        """
        base = self.active_before_tree
        if not base:
            return
        async with self._repo_guard():
            current = await self._snapshot_tree()
            if current != base:
                turn = self.active_turn or {}
                already_saved = any(c.get("attempt") == self.attempt
                                    and c.get("before_tree") == base and c.get("after_tree") == current
                                    and c.get("patch") for c in self.checkpoints)
                if not already_saved:
                    await self._record_checkpoint(
                        turn.get("agent") or self.last_agent or "unknown",
                        turn.get("role") or self.last_role or "builder", base, current,
                        before_state=self.active_before_state)
                    self._add(Message("system", "Recovered an interrupted turn's changes as a safe checkpoint.", kind="checkpoint"))
        marker = (self.active_before_tree, self.active_before_state, self.active_turn)
        self.active_before_tree = None
        self.active_before_state = None
        self.active_turn = None
        try:
            self._save()
        except Exception:
            self.active_before_tree, self.active_before_state, self.active_turn = marker
            raise

    async def recover_interrupted_edits(self) -> None:
        """Public entry (startup / user cancel) to run interrupted-edit recovery."""
        if not self.active_before_tree:
            return
        async with self._run_lock:
            if self.busy:
                return
            await self.initialize_repo()
            await self._recover_active_before_tree()

    async def run_once(
        self,
        agent_name: str | None = None,
        role: str | None = None,
        extra: str | None = None,
    ) -> AgentResult:
        async with self._run_lock:
            if self.in_design_gate:
                return AgentResult(ok=False, failure_kind="fatal",
                                   error="Task is in the design gate; approve or reject the design first.")
            try:
                self._approved_design_contract()
            except ValueError as exc:
                self.status = "blocked"
                self.auto_mode = False
                self._add(Message("system", str(exc), kind="error"))
                self._save()
                self._emit_state()
                return AgentResult(ok=False, failure_kind="fatal", error=str(exc))
            try:
                await self.initialize_repo()
                # Recovery is mandatory before any subsequent writer may run.
                await self._recover_active_before_tree()
            except Exception as exc:
                self.status = "blocked"
                self.auto_mode = False
                self._add(Message("system", f"Repository recovery failed: {exc}", kind="error"))
                self._emit_state()
                return AgentResult(ok=False, failure_kind="fatal", error=str(exc))
            # Nothing is runnable (work finished, or the plan is halted). A turn here
            # would be a reviewer on an empty diff — unless the human is asking for
            # something new, which starts a follow-up built from the current tree.
            follow_up = False
            status_before = self.status
            no_work = self.auto_block_reason
            if no_work:
                if (extra or "").strip() and role in (None, "builder"):
                    follow_up = True
                    role = "builder"
                else:
                    return AgentResult(ok=False, failure_kind="fatal", error=no_work)
            role = role if role in ROLE_NAMES else self.next_role
            candidates = self.eligible_agents(role)
            if agent_name:
                if agent_name not in AGENT_NAMES:
                    return AgentResult(ok=False, error=f"Unknown agent: {agent_name}", failure_kind="fatal")
                self._refresh_provider(agent_name)
                if not self.agents[agent_name].available:
                    return AgentResult(ok=False, error=f"{agent_name} CLI is not installed", failure_kind="fatal")
            elif candidates:
                agent_name = candidates[0]
            else:
                return AgentResult(ok=False, error="No agent is currently available", failure_kind="transient",
                                   retry_at=self.earliest_retry())

            assert agent_name is not None
            async with self._repo_guard():
                self.status = "running"
                self.current_agent = agent_name
                self.current_role = role
                self.attempt += 1
                provider = self.provider_states[agent_name]
                provider.update({"status": "running", "pid": None})
                self._save()
                self._emit_state()

                result: AgentResult
                before_tree = ""
                try:
                    before_tree = await self._snapshot_tree()
                    if (role == "reviewer" and not extra and self.open_findings
                            and before_tree == self.last_review_tree):
                        return self._skip_unchanged_review(before_tree)
                    # Mark this turn's baseline so an interruption after this point is
                    # recoverable into a checkpoint (see _recover_active_before_tree).
                    # Captured before a follow-up opens, so reverting this turn also
                    # removes the follow-up it started.
                    self.active_before_tree = before_tree
                    self.active_before_state = self._execution_state()
                    if follow_up:
                        # Reverting must land back on the finished/halted task as it was.
                        self.active_before_state["status"] = status_before
                        self._begin_follow_up(extra or "", before_tree)
                    else:
                        self.active_before_state["next_role"] = role
                    self.active_turn = {"agent": agent_name, "role": role}
                    # Second design-staleness check — under the repo lock, adjacent to the
                    # real build baseline, and cleared ONLY when a build genuinely starts.
                    # Drift is context, not a failure: if the tree changed between approval
                    # and this first build turn, absorb it as a safe checkpoint, re-anchor
                    # the baseline, and hand the builder the diff to work from — the run
                    # keeps going instead of dying.
                    if self.design_needs_base_check:
                        if self.implementation_base_tree and before_tree != self.implementation_base_tree:
                            await self._absorb_external_drift(
                                self.implementation_base_tree, before_tree, "after design approval")
                            self.active_before_tree = before_tree
                        self.design_needs_base_check = False
                    session_id = self.sessions.get(agent_name)
                    # Snapshot the config generation: if the model is changed mid-run,
                    # this turn's returned session id belongs to the OLD model and must
                    # be discarded rather than written back and resumed.
                    session_gen_at_start = self.session_gen.get(agent_name, 0)
                    if self.session_turns.get(agent_name, 0) >= self.max_session_turns:
                        session_id = None
                        self.sessions[agent_name] = None
                        self.session_turns[agent_name] = 0
                        self._add(Message("system", f"Rotated {agent_name} session to cap context growth", kind="status"))
                    turn_extra = extra
                    if self.pending_drift_note:
                        note = self.pending_drift_note
                        turn_extra = f"{note}\n\n{extra}" if extra else note
                        self.pending_drift_note = None
                    prompt = self._build_prompt(agent_name, role, before_tree, bool(session_id), turn_extra)

                    def on_event(kind: str, text: str) -> None:
                        self._activity(agent_name or "agent", kind, text)

                    def on_process(pid: int | None) -> None:
                        self.current_pid = pid
                        self.provider_states[agent_name]["pid"] = pid
                        self._emit({"type": "process", "agent": agent_name, "pid": pid})

                    # Persist the turn baseline to disk BEFORE the long, kill-prone agent
                    # call, so even a hard SIGKILL leaves a recoverable marker.
                    self._save()
                    result = await self.agents[agent_name].run(
                        prompt,
                        session_id,
                        on_event,
                        self.models.get(agent_name),
                        await self._launch_effort(agent_name),
                        on_process,
                        allow_build=self.allow_build_commands,
                    )
                    # Snapshot, count usage, and checkpoint BEFORE branching on
                    # success. A failed/rate-limited turn can still have written files
                    # and spent tokens; both must be captured so revert can undo the
                    # partial edit and the dashboard reflects real usage.
                    after_tree = await self._snapshot_tree()
                    self._update_stats(agent_name, result)
                    checkpoint = await self._record_checkpoint(
                        agent_name, role, before_tree, after_tree,
                        before_state=self.active_before_state)
                    # The turn's work is now a durable checkpoint; clear the recovery marker.
                    self.active_before_tree = None
                    self.active_before_state = None
                    self.active_turn = None
                    if checkpoint["changed"]:
                        self._add(Message("system", f"Captured {agent_name} change as safe checkpoint (no commit)", kind="checkpoint"))

                    if not result.ok:
                        self._mark_provider_failure(agent_name, result)
                        self.status = "idle"
                        self._add(Message("system", f"{agent_name} {result.failure_kind or 'error'}: {result.error}", kind="error"))
                        return result

                    self.round += 1
                    if self.session_gen.get(agent_name, 0) == session_gen_at_start:
                        self.sessions[agent_name] = result.session_id
                        self.session_turns[agent_name] = self.session_turns.get(agent_name, 0) + 1
                    else:
                        # Model changed during this turn: drop the now-stale session so the
                        # next run starts fresh under the newly selected model.
                        self.sessions[agent_name] = None
                        self.session_turns[agent_name] = 0
                    self._mark_provider_success(agent_name)
                    summary = self._summary_from_result(result)
                    self.append_blackboard(f"{agent_name} ({role})", summary)
                    self._add(Message(agent_name, result.text or "(no output)"))

                    decision = result.decision
                    if role == "builder":
                        # Builder failing to declare a decision defaults to handing off to
                        # review (fail toward MORE scrutiny, never toward completion).
                        decision = decision or "READY_FOR_REVIEW"
                        if decision == "BLOCKED":
                            self._finish_stage("blocked", after_tree)
                        else:
                            self.next_role = "reviewer"
                            self.status = "idle"
                    elif role == "fixer":
                        # A fixer pass ran; hand back to the reviewer to re-verify. The
                        # baseline is NOT advanced here, so the re-review sees the full
                        # builder+fixer diff rather than an empty base==head range.
                        decision = decision or "FIXED"
                        if decision == "BLOCKED":
                            self._finish_stage("blocked", after_tree)
                        else:
                            for f in self.open_findings:
                                f["status"] = "fixed"
                            self.next_role = "reviewer"
                            self.status = "idle"
                    else:  # reviewer
                        # A reviewer must return exactly one valid final decision. Missing,
                        # conflicting, wrong-role, or semantically inconsistent output is a
                        # protocol error — NEVER default to REVIEW_PASS (that would let a
                        # broken response complete the work). Retry the review once, then
                        # block for a human.
                        raw = result.decision
                        review_findings = list(result.findings or [])
                        if raw == "DONE":
                            raw = "REVIEW_PASS"
                        if raw == "CONTINUE":
                            raw = "NEEDS_FIX" if review_findings else None

                        protocol_error = None
                        if raw not in ("REVIEW_PASS", "NEEDS_FIX", "BLOCKED"):
                            protocol_error = "no single valid reviewer decision"
                        elif raw == "REVIEW_PASS" and review_findings:
                            protocol_error = "REVIEW_PASS included findings"
                        elif raw == "NEEDS_FIX" and not review_findings:
                            protocol_error = "NEEDS_FIX included no parseable findings"

                        if protocol_error:
                            self.protocol_retries += 1
                            if self.protocol_retries <= 1:
                                self.next_role = "reviewer"
                                self.status = "idle"
                                self._add(Message(
                                    "system",
                                    f"Reviewer protocol error ({protocol_error}); retrying the review once.",
                                    kind="error",
                                ))
                            else:
                                self.status = "blocked"
                                self.auto_mode = False
                                self._add(Message(
                                    "system",
                                    f"Reviewer protocol error persisted after a retry ({protocol_error}); "
                                    "blocking for human review.",
                                    kind="error",
                                ))
                        else:
                            self.protocol_retries = 0
                            if raw == "REVIEW_PASS":
                                # Persist the node's resolved findings BEFORE clearing the
                                # working set, so the UI can show what was found and fixed.
                                self.fix_rounds = 0
                                self._finish_stage("done", after_tree)
                                self.open_findings = []
                            elif raw == "BLOCKED":
                                self._finish_stage("blocked", after_tree)
                            else:  # NEEDS_FIX
                                self.open_findings = review_findings
                                self.last_review_tree = after_tree
                                self.fix_rounds += 1
                                cap = self._fix_cap()
                                if self.fix_rounds > cap:
                                    self._add(Message("system", f"Review/fix did not converge after {cap} fix rounds; sub-task needs human review. Independent sub-tasks may continue.", kind="error"))
                                    self._finish_stage("blocked", after_tree)
                                else:
                                    self.next_role = "fixer"
                                    self.status = "idle"
                    self.last_agent = agent_name
                    self.last_role = role
                    self._save()
                    self._emit_state()
                    return result
                except asyncio.CancelledError:
                    # A shutdown cancel must preserve auto_mode so the task resumes
                    # after restart; only a user pause/cancel parks it.
                    if not self._shutting_down:
                        self.status = "paused"
                        self.auto_mode = False
                    self._save()
                    raise
                except Exception as exc:  # durable boundary around all adapter/Git failures
                    result = AgentResult(ok=False, error=str(exc), failure_kind="fatal")
                    self._mark_provider_failure(agent_name, result)
                    self.status = "error"
                    self.auto_mode = False
                    self._add(Message("system", f"Turn failed safely: {exc}", kind="error"))
                    return result
                finally:
                    self.current_agent = None
                    self.current_role = None
                    self.current_pid = None
                    if self.provider_states[agent_name].get("status") == "running":
                        self.provider_states[agent_name]["status"] = "available"
                    self.provider_states[agent_name]["pid"] = None
                    self._save()
                    self._emit_state()

    # ---- design gate -----------------------------------------------------
    def _build_design_prompt(self) -> str:
        context = self._read_tail(self.context_path, 6000)
        initial = ""
        if context.strip():
            initial = f"Initial conversation and starting state:\n<<<CONTEXT\n{context}\nCONTEXT\n\n"
        feedback = ""
        if self.design_feedback.strip():
            feedback = (
                "The previous design was not approved. Address this reviewer feedback "
                f"and produce a revised design:\n<<<FEEDBACK\n{self.design_feedback.strip()}\nFEEDBACK\n\n"
            )
        return (
            initial + feedback +
            f"Task: {self.instruction}\n"
            "Role: DESIGN. This is a READ-ONLY design pass — do not modify, create, "
            "or delete any files. Inspect the repository read-only to ground your "
            "plan in the real code.\n"
            "Produce a concrete implementation design as Markdown covering: a one-line "
            "restatement of the goal, the key files/areas to change, the proposed "
            "approach, notable risks or open questions, and a numbered step-by-step "
            "plan. Be specific to this repository; avoid generic advice.\n"
            "\nCRITICAL OUTPUT RULE: write the COMPLETE design as Markdown directly in "
            "your final reply. Do NOT save it only to an external plan file, and do NOT "
            "reply with just a file path or a short summary — the dashboard captures "
            "your reply verbatim and shows it to the human, so the full design must be "
            "in the reply itself. If you have questions for the human, put them under a "
            "`## Open questions` heading as a numbered list at the end.\n"
            "\nThen break the work into an ordered list of small, independently reviewable "
            "sub-tasks and emit them in a machine-readable block titled `AGENTIC_TASKS:` "
            "with one task per line in exactly this shape:\n"
            "  - t1 [small] deps=() : short imperative title\n"
            "  - t2 [medium] deps=(t1) : short imperative title\n"
            "Rules: ids are unique tokens (t1, t2, …); risk is one of small|medium|large "
            "(large = migrations, security, concurrency, or many durable decisions); "
            "`deps=(...)` lists ids that must finish first (empty parens if none). Keep it "
            "to the fewest sub-tasks that are each reviewable on their own — a tiny change "
            "can be a single task.\n"
        )

    @staticmethod
    def _design_is_complete(text: str) -> tuple[bool, str]:
        """Reject design output that is just a file path or too short to be the design."""
        body = (text or "").strip()
        if len(body) < 250:
            return False, "the design reply was too short to be a full design"
        lowered = body.lower()
        # A reply dominated by "written to ~/.claude/plans/....md" with little else.
        points_at_plan_file = ("plans/" in lowered or "plan file" in lowered) and ".md" in lowered
        if points_at_plan_file and (len(body) < 700 or body.count("\n") < 8):
            return False, "the design reply only pointed at an external plan file"
        return True, ""

    async def run_design(
        self, agent_name: str | None = None, extra: str | None = None,
        resume: bool = False,
    ) -> AgentResult:
        """Run one read-only design pass and park the task for human approval.

        The adapter enforces read-only (Claude plan mode / Codex read-only sandbox),
        so this never mutates the repository. The design text is Python-owned: it is
        captured from the agent's output and written to artifacts/DESIGN.md; the
        agent never touches that file.
        """
        async with self._run_lock:
            if self.busy:
                return AgentResult(ok=False, error="A turn is already running.", failure_kind="transient")
            await self.initialize_repo()
            # Cheap refine: if we're answering questions and still have the design
            # conversation's session on the provider that owns it, resume that session
            # and send only the answer — no re-scan, no re-sending the whole design.
            resume_session: str | None = None
            if resume and self.design_session and self.design_session_agent:
                owner = self.design_session_agent
                self._refresh_provider(owner)
                if self.agents[owner].available and self.provider_states[owner].get("status") in ("available", "running"):
                    resume_session = self.design_session
                    agent_name = owner
            preferred = agent_name if agent_name in AGENT_NAMES else self.primary_agent
            chosen: str | None = None
            for name in (preferred, self._other_agent(preferred)):
                self._refresh_provider(name)
                if self.agents[name].available and self.provider_states[name].get("status") in ("available", "running"):
                    chosen = name
                    break
            if not chosen:
                return AgentResult(ok=False, error="No agent is currently available for design",
                                   failure_kind="transient", retry_at=self.earliest_retry())
            # Only resume if the session's owner is actually the chosen provider.
            if resume_session and chosen != self.design_session_agent:
                resume_session = None

            async with self._repo_guard():
                self.phase = PHASE_DESIGNING
                self.status = "running"
                self.current_agent = chosen
                self.current_role = "design"
                self.attempt += 1
                self.provider_states[chosen].update({"status": "running", "pid": None})
                self._save()
                self._emit_state()
                try:
                    if resume_session:
                        # The resumed session already holds the prior design and its open
                        # questions, so send only the human's answer + a re-emit instruction.
                        prompt = (
                            "The human reviewed your design and replied:\n"
                            f"<<<ANSWER\n{(extra or '').strip()}\nANSWER\n\n"
                            "Revise the design to incorporate this. Re-emit the COMPLETE updated "
                            "design as Markdown (full plan inline; a `## Open questions` section only "
                            "if questions remain), followed by the full `AGENTIC_TASKS:` block. Keep "
                            "everything the answer does not change.\n"
                        )
                    else:
                        prompt = self._build_design_prompt()
                        if extra:
                            prompt += f"\nAdditional instruction for this pass: {extra}\n"

                    def on_event(kind: str, text: str) -> None:
                        self._activity(chosen, kind, text)

                    def on_process(pid: int | None) -> None:
                        self.current_pid = pid
                        self.provider_states[chosen]["pid"] = pid
                        self._emit({"type": "process", "agent": chosen, "pid": pid})

                    # Resume the design session when refining (cheap); otherwise start fresh.
                    # read_only=True enforces no writes in the adapter either way.
                    result = await self.agents[chosen].run(
                        prompt, resume_session, on_event,
                        self.models.get(chosen), await self._launch_effort(chosen), on_process,
                        read_only=True,
                    )
                    # Remember the (possibly new) design session so the next answer can resume it.
                    if result.ok and result.session_id:
                        self.design_session = result.session_id
                        self.design_session_agent = chosen
                    if not result.ok:
                        self._mark_provider_failure(chosen, result)
                        # A failed design must never become an implicit skip-design.
                        complete, _ = self._design_is_complete(self.design_text)
                        digest = hashlib.sha256(self.design_text.encode("utf-8")).hexdigest()
                        valid_prior = complete and self.design_digest == digest
                        if self._plan_block_present(self.design_text):
                            valid_prior = valid_prior and bool(self.proposed_tasks) and self._validate_plan(self.proposed_tasks)[0]
                        self.phase = PHASE_AWAITING_DESIGN if valid_prior else PHASE_DESIGNING
                        self.status = "idle"
                        self._add(Message("system", f"{chosen} design {result.failure_kind or 'error'}: {result.error}", kind="error"))
                        return result

                    design_text = (result.text or "").strip()
                    complete, why = self._design_is_complete(design_text)
                    if not complete:
                        # Don't advance to approval on a path/summary-only reply. Keep
                        # the reply visible, stay in the design stage, and re-ask for the
                        # full design on the next pass.
                        self._mark_provider_success(chosen)
                        self._update_stats(chosen, result)
                        self.design_agent = chosen
                        self.design_text = design_text or "(no design output)"
                        self.design_digest = None
                        self.design_approved_digest = None
                        self.proposed_tasks = []  # incomplete design carries no usable plan
                        self.design_feedback = (
                            "Your previous reply did not contain the full design (" + why +
                            "). Output the COMPLETE design as Markdown directly in your reply, "
                            "not a file path or a summary."
                        )
                        self.phase = PHASE_DESIGNING
                        self.status = "idle"
                        self._add(Message(chosen, design_text or "(no design output)", kind="design"))
                        self._add(Message("system", f"Design was incomplete ({why}); run the design again to get the full plan.", kind="error"))
                        self._save()
                        self._emit_state()
                        return result

                    # If a plan block is present it must be a valid DAG. An invalid
                    # plan keeps the task in the design gate (like an incomplete design)
                    # rather than advancing a broken/cyclic plan toward approval.
                    parsed_plan = self._parse_plan_tasks(design_text)
                    if self._plan_block_present(design_text):
                        plan_ok, plan_why = self._validate_plan(parsed_plan)
                        if not plan_ok:
                            self._mark_provider_success(chosen)
                            self._update_stats(chosen, result)
                            self.design_agent = chosen
                            self.design_text = design_text
                            self.design_digest = None
                            self.design_approved_digest = None
                            self.proposed_tasks = []
                            self.design_feedback = (
                                f"The AGENTIC_TASKS plan was invalid ({plan_why}). Re-emit a corrected "
                                "plan: unique ids, dependencies that reference existing ids, no self-"
                                "dependencies, no cycles, and at least one dependency-free root task."
                            )
                            self.phase = PHASE_DESIGNING
                            self.status = "idle"
                            self._add(Message(chosen, design_text, kind="design"))
                            self._add(Message("system", f"Design plan was invalid ({plan_why}); run the design again to correct the sub-task plan.", kind="error"))
                            self._save()
                            self._emit_state()
                            return result

                    self.design_agent = chosen
                    self.design_text = design_text
                    self.proposed_tasks = parsed_plan if self._plan_block_present(design_text) else []
                    self.design_digest = hashlib.sha256(design_text.encode("utf-8")).hexdigest()
                    self.design_approved_digest = None  # a new design supersedes any prior approval
                    self.implementation_base_tree = None
                    self.design_needs_base_check = False
                    self.design_feedback = ""
                    self.repo_tree_at_design = await self._snapshot_tree()
                    os.makedirs(self.artifacts_dir, exist_ok=True)
                    with open(self.design_artifact_path, "w", encoding="utf-8") as handle:
                        handle.write(f"# Design — task {self.id}\n\n")
                        handle.write(f"*Author: {chosen} · repo tree `{self.repo_tree_at_design[:12]}`*\n\n")
                        handle.write(design_text + "\n")
                    for path, mode in ((self.artifacts_dir, 0o700), (self.design_artifact_path, 0o600)):
                        try:
                            os.chmod(path, mode)
                        except OSError:
                            pass
                    self._mark_provider_success(chosen)
                    self._update_stats(chosen, result)
                    self.phase = PHASE_AWAITING_DESIGN
                    self.status = "idle"
                    self.last_agent = chosen
                    self.last_role = "design"
                    self._add(Message(chosen, design_text, kind="design"))
                    plan_note = (f" Proposed {len(self.proposed_tasks)} sub-task(s)."
                                 if self.proposed_tasks else "")
                    self._add(Message("system", f"Design ready for your review — approve or reject.{plan_note}", kind="status"))
                    self._save()
                    self._emit_state()
                    return result
                except asyncio.CancelledError:
                    if not self._shutting_down:
                        self.status = "paused"
                        self.auto_mode = False
                    self._save()
                    raise
                except Exception as exc:  # durable boundary
                    result = AgentResult(ok=False, error=str(exc), failure_kind="fatal")
                    self._mark_provider_failure(chosen, result)
                    self.status = "error"
                    self._add(Message("system", f"Design turn failed safely: {exc}", kind="error"))
                    return result
                finally:
                    self.current_agent = None
                    self.current_role = None
                    self.current_pid = None
                    if self.provider_states[chosen].get("status") == "running":
                        self.provider_states[chosen]["status"] = "available"
                    self.provider_states[chosen]["pid"] = None
                    self._save()
                    self._emit_state()

    async def approve_design(self) -> tuple[bool, str]:
        """Approve the pending design and enter the build loop.

        This is the implementation boundary. Drift since the design pass is captured
        as an external checkpoint and handed to the first builder for reconciliation;
        approval binds the current tree rather than rejecting the design as stale.
        """
        async with self._run_lock:
            if self.busy:
                return False, "Cannot approve while an agent is running."
            if self.phase != PHASE_AWAITING_DESIGN:
                return False, "No design is awaiting approval."
            complete, why = self._design_is_complete(self.design_text)
            digest = hashlib.sha256(self.design_text.encode("utf-8")).hexdigest()
            if not complete or not self.design_digest or self.design_digest != digest:
                return False, f"Design is incomplete or its digest is invalid ({why or 'digest mismatch'}); re-run the design."
            if self._plan_block_present(self.design_text) and not self.proposed_tasks:
                return False, "The design contains no valid proposed DAG; re-run the design."
            # A non-empty plan must be a valid, schedulable DAG before it can be bound —
            # otherwise the task would enter work mode with active_task_id=None and a
            # builder could run against the whole task, bypassing the approved plan.
            if self.proposed_tasks:
                plan_ok, plan_why = self._validate_plan(self.proposed_tasks)
                if not plan_ok:
                    return False, f"The proposed plan is invalid ({plan_why}); re-run the design to correct it."
            await self.initialize_repo()
            async with self._repo_guard():
                current_tree = await self._snapshot_tree()
                # Drift since the design was produced is context, not a blocker: absorb it
                # as a safe checkpoint and let the builder reconcile it, rather than walling
                # the user off with "re-run the design".
                if self.repo_tree_at_design and current_tree != self.repo_tree_at_design:
                    await self._absorb_external_drift(
                        self.repo_tree_at_design, current_tree, "since the design was produced")
                self.design_approved_digest = self.design_digest
                # Bind the approved tree and arm a second check: the first build turn
                # re-verifies the tree still matches, catching edits made between
                # approval and clicking Build.
                self.implementation_base_tree = current_tree
                self.design_needs_base_check = True
                self.phase = PHASE_WORK
                self.status = "idle"
                self.next_role = "builder"
                # Design turns are deliberately sessionless. Drop any older build or
                # review conversations too, so implementation begins from the approved
                # contract instead of pre-design assumptions. The contract is still
                # re-injected on every later resumed turn.
                for name in AGENT_NAMES:
                    self.sessions[name] = None
                    self.session_turns[name] = 0
                    self.session_gen[name] = self.session_gen.get(name, 0) + 1
                # Bind the approved DAG (if the design produced one) and activate the
                # first ready node. Empty plan => single-implicit-task behaviour.
                self.plan_tasks = [dict(t) for t in self.proposed_tasks]
                self.active_task_id = None
                self.open_findings = []
                self.fix_rounds = 0
                self.protocol_retries = 0
                plan_note = ""
                if self.plan_tasks:
                    ready = self._ready_nodes()
                    if not ready:
                        # Should be unreachable after validation, but never enter work
                        # mode with a bound-but-unstartable plan.
                        self.plan_tasks = []
                        self.phase = PHASE_AWAITING_DESIGN
                        self.design_approved_digest = None
                        return False, "The proposed plan has no runnable root sub-task; re-run the design."
                    ready[0]["status"] = "active"
                    self.active_task_id = ready[0]["id"]
                    plan_note = f" {len(self.plan_tasks)} sub-task(s) queued."
                    # A fixed 12-round default can't finish a 13-node plan in auto mode.
                    # Budget each node's worst case: build + review, plus fix/re-review
                    # pairs up to its risk cap. Only ever raise a human-set limit.
                    budget = self.round + sum(
                        2 + 2 * RISK_FIX_CAP.get(t.get("risk"), 2) for t in self.plan_tasks)
                    budget = min(budget, MAX_ROUNDS_LIMIT)
                    if budget > self.max_rounds:
                        self.max_rounds = budget
                        plan_note += f" Auto safety limit raised to {budget} rounds for this plan."
                digest = (self.design_digest or "")[:12]
                self._add(Message("system", f"Design approved ({digest}); starting the build loop.{plan_note}", kind="status"))
                self._save()
                self._emit_state()
                return True, "Approved."

    def reject_design(self, feedback: str = "") -> tuple[bool, str]:
        """Reject the pending design; record feedback for the next design pass."""
        if self.phase != PHASE_AWAITING_DESIGN:
            return False, "No design is awaiting approval."
        self.design_feedback = (feedback or "").strip()
        self.design_approved_digest = None
        self.phase = PHASE_DESIGNING
        self.status = "idle"
        note = self.design_feedback or "(no specific feedback)"
        self._add(Message("You", f"Rejected the design. Feedback: {note}", kind="status"))
        self._add(Message("system", "Design rejected; run design again to revise.", kind="status"))
        self._save()
        self._emit_state()
        return True, "Rejected."

    async def cancel_current(self) -> None:
        if self.current_agent:
            await self.agents[self.current_agent].cancel()
        self.auto_mode = False
        if self.status == "running":
            self.status = "paused"
        self._save()
        self._emit_state()

    def add_user_message(self, text: str) -> None:
        self.append_blackboard("You", text)
        # "completed" is left alone: finished work reopens only through a follow-up
        # request or a reopened sub-task, never as a side effect of a chat message.
        if self.status in ("blocked", "error", "paused"):
            self.status = "idle"
        self._add(Message("You", text))

    def set_model(
        self, agent_name: str, model: str | None,
        *, supported_efforts: list[str] | None = None,
    ) -> None:
        if agent_name not in AGENT_NAMES:
            return
        changed = self.models[agent_name] != (model or None)
        effort = self.efforts[agent_name]
        if (supported_efforts is not None and effort not in supported_efforts
                or changed and supported_efforts is None):
            self.efforts[agent_name] = None
        self.models[agent_name] = model or None
        self.sessions[agent_name] = None
        self.session_turns[agent_name] = 0
        # Bump the config generation so an in-flight turn started under the old model
        # cannot write its stale session id back and get resumed under the new model.
        self.session_gen[agent_name] = self.session_gen.get(agent_name, 0) + 1
        self._add(Message("system", f"{agent_name} model → {model or 'default'}; session reset", kind="status"))
        self._emit_state()

    async def _launch_effort(self, agent_name: str) -> str | None:
        """The saved effort, unless the live catalog says the CLI no longer accepts it."""
        effort = self.efforts.get(agent_name)
        if not effort or EFFORT_RESOLVER is None:
            return effort
        try:
            supported = await EFFORT_RESOLVER(agent_name, self.models.get(agent_name))
        except Exception:
            return effort   # discovery is advisory; never block a run on it
        if supported is None or effort in supported:
            return effort
        self.efforts[agent_name] = None
        self._add(Message("system", f"{agent_name} effort '{effort}' is no longer supported by "
                          f"{self.models.get(agent_name) or 'the default model'}; using default", kind="status"))
        self._emit_state()
        return None

    def wake(self) -> None:
        """Interrupt an Auto Run quota wait so the scheduler re-checks providers now."""
        self._wake.set()

    async def _wait_for_retry(self, retry_at: float) -> None:
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(1, retry_at - _now()))
        except asyncio.TimeoutError:
            pass

    def set_effort(self, agent_name: str, effort: str | None) -> None:
        if agent_name not in AGENT_NAMES:
            return
        self.efforts[agent_name] = effort or None
        self._add(Message("system", f"{agent_name} effort → {effort or 'default'}", kind="status"))
        self._emit_state()

    def set_max_rounds(self, value: int) -> tuple[bool, str]:
        try:
            value = int(value)
        except (TypeError, ValueError):
            return False, "max rounds must be a number"
        if not 1 <= value <= MAX_ROUNDS_LIMIT:
            return False, f"max rounds must be between 1 and {MAX_ROUNDS_LIMIT}"
        self.max_rounds = value
        note = "" if value > self.round else f" (already at round {self.round}; auto will pause immediately)"
        self._add(Message("system", f"Auto safety limit → {value} rounds{note}.", kind="status"))
        self._save()
        self._emit_state()
        return True, f"max rounds {value}"

    def set_build_commands(self, enabled: bool) -> None:
        self.allow_build_commands = bool(enabled)
        state = "ENABLED" if self.allow_build_commands else "disabled"
        detail = (" — agents may now run npm/cargo/tests and reach the network; this "
                  "effectively allows arbitrary code, so use it only on trusted repos"
                  if self.allow_build_commands else "")
        self._add(Message("system", f"Build/test commands {state}{detail}.", kind="status"))
        self._save()
        self._emit_state()

    def set_roles(self, primary: str, reviewer: str) -> None:
        if primary not in AGENT_NAMES or reviewer not in AGENT_NAMES or primary == reviewer:
            raise ValueError("Builder and reviewer must be different installed agent names.")
        self.primary_agent = primary
        self.reviewer_agent = reviewer
        self._add(Message("system", f"Roles → builder {primary}, reviewer {reviewer}", kind="status"))


class TaskManager:
    def __init__(self, tasks_dir: str | None = None):
        self.tasks_dir = tasks_dir or TASKS_DIR
        self.tasks: dict[str, Task] = {}
        self.runners: dict[str, asyncio.Task] = {}
        self.runner_kinds: dict[str, str] = {}   # task_id -> "once" | "design" | "auto"
        self.load_errors: list[str] = []
        self._reserved_ids: set[str] = set()   # ids handed out but not yet registered
        os.makedirs(self.tasks_dir, exist_ok=True)
        self._load_all()

    def _register_runner(self, task_id: str, runner: asyncio.Task, kind: str) -> None:
        self.runners[task_id] = runner
        self.runner_kinds[task_id] = kind

        def _clear(_future, tid=task_id):
            self.runners.pop(tid, None)
            self.runner_kinds.pop(tid, None)

        runner.add_done_callback(_clear)

    def _load_all(self) -> None:
        for name in sorted(os.listdir(self.tasks_dir)):
            state_path = os.path.join(self.tasks_dir, name, "state.json")
            if not os.path.isfile(state_path):
                continue
            try:
                with open(state_path, encoding="utf-8") as handle:
                    data = json.load(handle)
                task = Task(
                    data["id"], data["repo_path"], data["instruction"],
                    initial_context=data.get("initial_context", ""),
                    primary_agent=data.get("primary_agent", "Claude"),
                    reviewer_agent=data.get("reviewer_agent", "Codex"),
                    auto_mode=data.get("auto_mode", False),
                    max_rounds=data.get("max_rounds", 12),
                    max_session_turns=data.get("max_session_turns", 4),
                    timeout_seconds=data.get("timeout_seconds", 1800),
                    storage_root=self.tasks_dir,
                )
                task.apply_state(data)
                self.tasks[task.id] = task
            except Exception as exc:
                self.load_errors.append(f"{state_path}: {exc}")

    async def create(
        self,
        repo_path: str,
        instruction: str,
        *,
        initial_context: str = "",
        primary_agent: str = "Claude",
        reviewer_agent: str = "Codex",
        auto_mode: bool = False,
        max_rounds: int = 12,
        skip_design: bool = False,
        allow_build_commands: bool = False,
    ) -> Task:
        # Reserve the id synchronously: initialize_repo() awaits, and a concurrent
        # create with the same instruction must not get the same id/storage dir.
        task_id = self._unique_slug(instruction)
        self._reserved_ids.add(task_id)
        try:
            return await self._create_reserved(
                task_id, repo_path, instruction, initial_context=initial_context,
                primary_agent=primary_agent, reviewer_agent=reviewer_agent,
                auto_mode=auto_mode, max_rounds=max_rounds, skip_design=skip_design,
                allow_build_commands=allow_build_commands)
        finally:
            self._reserved_ids.discard(task_id)

    async def _create_reserved(
        self, task_id: str, repo_path: str, instruction: str, *, initial_context: str,
        primary_agent: str, reviewer_agent: str, auto_mode: bool, max_rounds: int,
        skip_design: bool, allow_build_commands: bool,
    ) -> Task:
        task = Task(
            task_id, repo_path, instruction,
            initial_context=initial_context,
            primary_agent=primary_agent,
            reviewer_agent=reviewer_agent,
            auto_mode=auto_mode,
            max_rounds=max_rounds,
            storage_root=self.tasks_dir,
            allow_build_commands=allow_build_commands,
        )
        if not skip_design:
            # Persist the gate before scheduling its asynchronous first turn.
            task.phase = PHASE_DESIGNING
        await task.initialize_repo()
        self.tasks[task.id] = task
        task._add(Message("system", f"Task adopted current repository state at {task.repo_root}", kind="checkpoint"))
        # Design-first by default: every task begins with a read-only design pass the
        # human approves before any code is written. `skip_design` is the escape hatch.
        if skip_design:
            if auto_mode:
                self.start_auto(task.id)
        else:
            self.start_design(task.id)
        return task

    def get(self, task_id: str) -> Task | None:
        return self.tasks.get(task_id)

    def list(self) -> list[dict]:
        items = [{
            "id": task.id,
            "instruction": task.instruction,
            "status": task.status,
            "next_role": task.next_role,
            "auto_mode": task.auto_mode,
            "round": task.round,
            "messages": len(task.messages),
            "updated": task.updated,
        } for task in self.tasks.values()]
        return sorted(items, key=lambda item: item["updated"], reverse=True)

    def start_auto(self, task_id: str) -> bool:
        task = self.get(task_id)
        if not task:
            return False
        existing = self.runners.get(task_id)
        if existing and not existing.done():
            # A turn is already running. Mark auto on, and if it's a one-shot/design
            # runner (not the auto loop), chain the auto loop to start when it finishes
            # — otherwise Auto would show as active while nothing further runs.
            task.auto_mode = True
            task._save()
            task._emit_state()
            if self.runner_kinds.get(task_id) != "auto":
                def _chain(_future, tid=task_id):
                    t = self.get(tid)
                    if (t and t.auto_mode and not t.in_design_gate and not t.auto_block_reason
                            and t.status not in ("completed", "blocked", "error", "paused")):
                        self.start_auto(tid)
                existing.add_done_callback(_chain)
            return True
        if task.in_design_gate or task.auto_block_reason:
            return False
        task.auto_mode = True
        if task.status in ("paused", "waiting_quota", "error", "completed", "blocked"):
            task.status = "idle"
        runner = asyncio.create_task(self._auto_loop(task), name=f"agentic-{task.id}")
        self._register_runner(task_id, runner, "auto")
        task._save()
        task._emit_state()
        return True

    def start_once(
        self,
        task_id: str,
        *,
        agent_name: str | None = None,
        role: str | None = None,
        extra: str | None = None,
        user_message: str | None = None,
    ) -> bool:
        task = self.get(task_id)
        if not task or task.busy or task.in_design_gate:
            return False
        existing = self.runners.get(task_id)
        if existing and not existing.done():
            return False
        # With nothing runnable, only a request with text may start (as a follow-up).
        if task.auto_block_reason and not ((extra or "").strip() and role in (None, "builder")):
            return False
        if task.status in ("blocked", "paused", "error"):
            task.status = "idle"
        # Reserve the runner and persist its directed message in one synchronous
        # event-loop turn. A rejected start must not leave a message that looks
        # as though an agent accepted it.
        if user_message is not None:
            task.add_user_message(user_message)
        runner = asyncio.create_task(
            task.run_once(agent_name, role, extra),
            name=f"agentic-once-{task.id}",
        )
        self._register_runner(task_id, runner, "once")
        return True

    def start_design(
        self, task_id: str, *, agent_name: str | None = None, extra: str | None = None,
        resume: bool = False,
    ) -> bool:
        task = self.get(task_id)
        if not task or task.busy:
            return False
        existing = self.runners.get(task_id)
        if existing and not existing.done():
            return False
        runner = asyncio.create_task(
            task.run_design(agent_name, extra, resume=resume), name=f"agentic-design-{task.id}"
        )
        self._register_runner(task_id, runner, "design")
        return True

    async def _auto_loop(self, task: Task) -> None:
        excluded: set[str] = set()
        try:
            while task.auto_mode and task.status not in ("completed", "blocked"):
                if task.round >= task.max_rounds:
                    task.status = "paused"
                    task.auto_mode = False
                    task._add(Message("system", f"Paused at safety limit of {task.max_rounds} successful rounds", kind="status"))
                    break
                next_role = task.next_role
                # Independent review: a change must be reviewed by a *different*
                # provider than the one that built it. Prefer waiting for that
                # provider over letting a builder review (and rubber-stamp) its own
                # work. Only relax when no other provider could ever review.
                # Auto mode only (this loop): one provider reviews, the other writes.
                # A reviewer must differ from whoever last wrote (builder or fixer);
                # a fixer must differ from the reviewer that just filed the findings.
                # Manual runs call run_once directly and are intentionally unconstrained.
                turn_excluded = set(excluded)
                other = task._other_agent(task.last_agent) if task.last_agent else None
                # Risk policy: a small sub-task doesn't warrant paying for a cross-provider
                # turn; medium/large (and the single-implicit-task case) do.
                node = task._current_node()
                risk = node["risk"] if node else "medium"
                needs_independence = risk != "small" and (
                    (next_role == "reviewer" and task.last_role in ("builder", "fixer"))
                    or (next_role == "fixer" and task.last_role == "reviewer")
                )
                if (needs_independence and other
                        and task.agents.get(other) and task.agents[other].available):
                    turn_excluded.add(task.last_agent)
                candidates = task.eligible_agents(next_role, turn_excluded)
                if not candidates:
                    retry_at = task.earliest_retry()
                    if retry_at:
                        task.status = "waiting_quota"
                        task._save()
                        task._emit_state()
                        await task._wait_for_retry(retry_at)
                        excluded.clear()
                        continue
                    # No independent reviewer is coming back; fall back rather than
                    # deadlock, but say plainly that this review is not cross-provider.
                    candidates = task.eligible_agents(next_role, excluded)
                    if candidates and needs_independence and task.last_agent in candidates:
                        task._add(Message("system", f"No independent provider available; {candidates[0]} is handling {next_role} on its own change (not cross-provider).", kind="status"))
                    if not candidates:
                        task.status = "blocked"
                        task.auto_mode = False
                        task._add(Message("system", "No usable provider remains; authentication or configuration needs attention.", kind="error"))
                        break
                chosen = candidates[0]
                result = await task.run_once(chosen, task.next_role)
                if not task.auto_mode or task.status in ("completed", "blocked", "error"):
                    break
                if result.ok:
                    excluded.clear()
                    await asyncio.sleep(0.2)
                else:
                    excluded.add(chosen)
                    if len(excluded) >= len(AGENT_NAMES):
                        retry_at = task.earliest_retry()
                        if retry_at:
                            task.status = "waiting_quota"
                            task._save()
                            task._emit_state()
                            await task._wait_for_retry(retry_at)
                            excluded.clear()
                        else:
                            task.status = "blocked"
                            task.auto_mode = False
            # The loop can stop on its own (safety limit, no provider, plan done); the
            # dashboard must see that final status, not the last mid-run snapshot.
            if task.status == "waiting_quota":
                task.status = "idle"
            task._save()
            task._emit_state()
        except asyncio.CancelledError:
            # A shutdown cancel keeps auto_mode so resume_pending restarts the task
            # after a restart; only a user pause parks it.
            if not task._shutting_down:
                task.auto_mode = False
                if task.status not in ("completed", "blocked"):
                    task.status = "paused"
            task._save()
            task._emit_state()
            raise

    async def pause(self, task_id: str, *, cancel_current: bool = False) -> bool:
        task = self.get(task_id)
        if not task:
            return False
        task.auto_mode = False
        task.wake()   # a quota wait ends now instead of at the provider's retry time
        if cancel_current:
            await task.cancel_current()
        elif not task.busy and task.status not in ("completed", "blocked"):
            task.status = "paused"
            task._save()
            task._emit_state()
        runner = self.runners.get(task_id)
        if runner and not runner.done() and cancel_current:
            runner.cancel()
        elif runner and not runner.done() and not task.busy:
            runner.cancel()
        if cancel_current:
            # Let the cancelled runner unwind, then checkpoint any edits it left
            # mid-write so they remain revertible.
            if runner and not runner.done():
                try:
                    await runner
                except BaseException:
                    pass
            try:
                await task.recover_interrupted_edits()
            except Exception as exc:
                task.status = "blocked"
                task._add(Message("system", f"Cancelled-turn recovery failed: {exc}", kind="error"))
                task._emit_state()
        return True

    async def resume_pending(self) -> None:
        # Recover interrupted turns first so a resumed loop never builds on top of
        # un-checkpointed edits.
        for task in self.tasks.values():
            try:
                await task.recover_interrupted_edits()
            except Exception as exc:
                task.status = "blocked"
                task.auto_mode = False
                task._add(Message("system", f"Startup recovery failed; task will not resume: {exc}", kind="error"))
                task._emit_state()
        for task in self.tasks.values():
            if task.auto_mode and task.status not in ("completed", "blocked"):
                self.start_auto(task.id)

    async def shutdown(self) -> None:
        # Mark shutdown BEFORE cancelling so the runners' cancel handlers preserve
        # auto_mode (a restart should resume, not permanently pause).
        for task in self.tasks.values():
            task._shutting_down = True
        runners = [runner for runner in self.runners.values() if not runner.done()]
        for runner in runners:
            runner.cancel()
        if runners:
            await asyncio.gather(*runners, return_exceptions=True)

    def _unique_slug(self, text: str) -> str:
        base = "".join(char if char.isalnum() else "-" for char in text.lower())[:40].strip("-") or "task"
        slug, number = base, 2
        while (slug in self.tasks or slug in self._reserved_ids
               or os.path.exists(os.path.join(self.tasks_dir, slug))):
            slug = f"{base}-{number}"
            number += 1
        return slug
