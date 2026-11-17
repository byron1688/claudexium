"""Robust headless adapters for Claude Code and Codex.

The orchestrator depends on a deliberately small, provider-neutral contract:
one prompt in, streamed activity plus a typed result out. Provider errors are
classified here so scheduling policy never has to scrape raw CLI output.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import time
from dataclasses import dataclass, field
from typing import Callable


EventCallback = Callable[[str, str], None]
ProcessCallback = Callable[[int | None], None]


@dataclass
class Usage:
    """Provider-neutral usage.

    ``input_tokens`` always means total input, including cached input. Cached
    and cache-write values are breakdowns and must not be added to it again.
    """

    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    def asdict(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_input_tokens": self.cache_write_input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
        }


@dataclass
class AgentResult:
    text: str = ""
    session_id: str | None = None
    ok: bool = True
    error: str | None = None
    failure_kind: str | None = None
    retry_at: float | None = None
    model: str | None = None
    usage: Usage = field(default_factory=Usage)
    cost: float | None = None
    decision: str | None = None
    findings: list | None = None
    pid: int | None = None


_DECISION_RE = re.compile(
    r"(?im)^\s*AGENTIC_DECISION\s*:\s*"
    r"(READY_FOR_REVIEW|CONTINUE|DONE|BLOCKED|REVIEW_PASS|NEEDS_FIX|FIXED)\s*$"
)


def parse_decision(text: str) -> str | None:
    """Return the agent's single final decision, or None if it is ambiguous.

    A response must contain exactly one *distinct* decision marker on its own line.
    Zero markers (missing/truncated) and conflicting markers (e.g. both REVIEW_PASS
    and NEEDS_FIX) both return None so callers can treat them as a protocol error
    rather than silently picking the first match and failing open.
    """
    found = {m.group(1).upper() for m in _DECISION_RE.finditer(text or "")}
    return next(iter(found)) if len(found) == 1 else None


_FINDING_RE = re.compile(
    r"(?im)^\s*[-*]\s*\[(low|medium|high|critical)\]\s*([^:\n]+?)\s*:\s*(.+?)\s*$"
)


def parse_findings(text: str) -> list:
    """Extract a reviewer's structured findings.

    Reviewers emit lines shaped ``- [severity] path/to/file: description`` under an
    ``AGENTIC_FINDINGS:`` header. The ``[severity]`` tag makes false positives on
    ordinary bullet lists unlikely.
    """
    out: list = []
    for i, m in enumerate(_FINDING_RE.finditer(text or "")):
        out.append({
            "id": f"f{i + 1}",
            "severity": m.group(1).lower(),
            "file": m.group(2).strip(),
            "note": m.group(3).strip(),
            "status": "open",
        })
    return out


def _retry_from_text(text: str, now: float | None = None) -> float | None:
    now = now or time.time()
    patterns = [
        (r"(?:retry|try again|resets?)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s)\b", 1),
        (r"(?:retry|try again|resets?)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m)\b", 60),
        (r"(?:retry|try again|resets?)\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\b", 3600),
    ]
    lowered = text.lower()
    for pattern, multiplier in patterns:
        match = re.search(pattern, lowered)
        if match:
            return now + float(match.group(1)) * multiplier
    return None


def classify_error(text: str, *, now: float | None = None) -> tuple[str, float | None]:
    lowered = (text or "").lower()
    if any(term in lowered for term in (
        "rate limit", "usage limit", "quota exceeded", "quota has been reached",
        "limit reached", "too many requests", "you've hit your limit",
    )):
        retry_at = _retry_from_text(lowered, now) or (now or time.time()) + 15 * 60
        return "rate_limit", retry_at
    if any(term in lowered for term in (
        "not logged in", "authentication", "unauthorized", "invalid api key",
        "login required", "access token", "forbidden",
    )):
        return "auth", None
    if any(term in lowered for term in (
        "timed out", "timeout", "temporarily unavailable", "overloaded",
        "connection reset", "connection refused", "network error", "internal server error",
        "service unavailable", "bad gateway",
    )):
        return "transient", (now or time.time()) + 60
    return "fatal", None


def _clean_codex_cmd(cmd: str) -> str:
    match = re.match(r"^/bin/\w+ -lc\s+(.*)$", cmd)
    inner = (match.group(1) if match else cmd).strip()
    if len(inner) >= 2 and inner[0] in "'\"" and inner[-1] == inner[0]:
        inner = inner[1:-1]
    return inner[:140]


def _summarize_claude_tool(block: dict) -> str:
    name = block.get("name", "tool")
    inp = block.get("input", {}) or {}
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        path = inp.get("file_path", "")
        verbs = {"Read": "reading", "Edit": "editing", "Write": "writing", "NotebookEdit": "editing"}
        return f"{verbs[name]} {os.path.basename(path) or path}"
    if name == "Bash":
        return "$ " + str(inp.get("command", ""))[:140]
    if name in ("Grep", "Glob"):
        return f"searching {str(inp.get('pattern', ''))[:80]}"
    if name == "TodoWrite":
        return "updating task plan"
    return name


# Opt-in build/test commands an agent may run when a task allows build commands.
# Leaves out git, curl/wget, rm, sudo, ssh, and shells so those are not approved
# directly — but this is NOT a sandbox: node/python/npm scripts can do any of it.
# Enable build commands only on repositories you trust.
CLAUDE_BUILD_TOOLS = (
    "Bash(npm:*)", "Bash(npx:*)", "Bash(pnpm:*)", "Bash(yarn:*)", "Bash(bun:*)",
    "Bash(node:*)", "Bash(deno:*)", "Bash(tsc:*)", "Bash(vite:*)", "Bash(jest:*)",
    "Bash(cargo:*)", "Bash(rustc:*)", "Bash(rustup:*)",
    "Bash(go:*)", "Bash(make:*)", "Bash(cmake:*)",
    "Bash(python:*)", "Bash(python3:*)", "Bash(pip:*)", "Bash(pip3:*)",
    "Bash(pytest:*)", "Bash(uv:*)", "Bash(poetry:*)",
)


class BaseAgent:
    name = "agent"
    role = ""
    cli = ""

    def __init__(self, cwd: str, timeout_seconds: int = 1800):
        self.cwd = cwd
        self.timeout_seconds = timeout_seconds
        self._proc: asyncio.subprocess.Process | None = None
        self._repo_lock_fd: int | None = None

    @property
    def available(self) -> bool:
        return shutil.which(self.cli) is not None

    async def cancel(self) -> None:
        proc = self._proc
        if proc and proc.returncode is None:
            await self._terminate(proc)

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
            return
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        await proc.wait()

    async def _run_jsonl(
        self,
        cmd: list[str],
        stdin_text: str,
        handle_stdout: Callable[[str], None],
        on_event: EventCallback | None,
        on_process: ProcessCallback | None,
    ) -> tuple[int, str, int | None, bool]:
        """Run a CLI while draining stdout and stderr concurrently."""

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=self.cwd,
            limit=16 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            pass_fds=(() if self._repo_lock_fd is None else (self._repo_lock_fd,)),
        )
        self._proc = proc
        if on_process:
            on_process(proc.pid)
        stderr_tail: list[str] = []

        async def feed_stdin() -> None:
            # Feed the prompt concurrently with draining. If the CLI exits early
            # (bad flag, auth, unknown model), the write raises BrokenPipe — swallow
            # it so the real error on stderr is still collected instead of masked.
            assert proc.stdin is not None
            try:
                proc.stdin.write(stdin_text.encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        async def drain_stdout() -> None:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                handle_stdout(raw.decode(errors="replace").strip())

        async def drain_stderr() -> None:
            assert proc.stderr is not None
            async for raw in proc.stderr:
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                stderr_tail.append(line)
                if len(stderr_tail) > 80:
                    del stderr_tail[:20]
                if on_event:
                    on_event("log", line[:500])

        timed_out = False
        try:
            await asyncio.wait_for(
                asyncio.gather(feed_stdin(), drain_stdout(), drain_stderr(), proc.wait()),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError:
            timed_out = True
            await self._terminate(proc)
        except asyncio.CancelledError:
            await self._terminate(proc)
            raise
        except Exception:
            # Parser/stream failures must not leave a writer running after its
            # caller has returned and released its repository lock.
            await self._terminate(proc)
            raise
        finally:
            self._proc = None
            if on_process:
                on_process(None)
        return proc.returncode or 0, "\n".join(stderr_tail), proc.pid, timed_out

    async def run(
        self,
        prompt: str,
        session_id: str | None = None,
        on_event: EventCallback | None = None,
        model: str | None = None,
        effort: str | None = None,
        on_process: ProcessCallback | None = None,
        read_only: bool = False,
        allow_build: bool = False,
    ) -> AgentResult:
        raise NotImplementedError


class ClaudeAgent(BaseAgent):
    name = "Claude"
    role = "builder or reviewer"
    cli = "claude"

    async def run(
        self,
        prompt: str,
        session_id: str | None = None,
        on_event: EventCallback | None = None,
        model: str | None = None,
        effort: str | None = None,
        on_process: ProcessCallback | None = None,
        read_only: bool = False,
        allow_build: bool = False,
    ) -> AgentResult:
        if not self.available:
            return AgentResult(ok=False, error="claude CLI not found on PATH", failure_kind="fatal")
        # `plan` mode disables Write/Edit at the tool layer (verified: it produces a
        # plan and touches no files). `acceptEdits` is the normal build/review mode.
        permission_mode = "plan" if read_only else "acceptEdits"
        cmd = [
            "claude", "-p", "--output-format", "stream-json", "--verbose",
            "--permission-mode", permission_mode,
        ]
        if allow_build and not read_only:
            # Auto-approve a fixed set of build/test commands so `npm install`,
            # `cargo build`, tests, etc. can run headless — without a blanket
            # --dangerously-skip-permissions. This is NOT a sandbox: node/python/npm
            # scripts can still run arbitrary code. --allowedTools is variadic, so each
            # tool is its own arg; --model after it ends the list.
            cmd += ["--allowedTools", *CLAUDE_BUILD_TOOLS]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        if session_id:
            cmd += ["--resume", session_id]

        final_text = ""
        sid = session_id
        actual_model = model
        usage = Usage()
        cost: float | None = None
        event_error = ""
        is_error = False

        def handle(line: str) -> None:
            nonlocal final_text, sid, actual_model, usage, cost, event_error, is_error
            if not line.startswith("{"):
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            etype = event.get("type")
            if etype == "system" and event.get("model"):
                actual_model = event["model"]
            elif etype == "assistant":
                message = event.get("message", {}) or {}
                actual_model = message.get("model") or actual_model
                for block in message.get("content", []) or []:
                    if block.get("type") == "text" and on_event:
                        on_event("text", str(block.get("text", "")).strip())
                    elif block.get("type") == "tool_use" and on_event:
                        on_event("tool", _summarize_claude_tool(block))
            elif etype == "result":
                sid = event.get("session_id") or sid
                is_error = bool(event.get("is_error", False))
                final_text = str(event.get("result") or "").strip()
                raw = event.get("usage", {}) or {}
                fresh = int(raw.get("input_tokens", 0) or 0)
                cached = int(raw.get("cache_read_input_tokens", 0) or 0)
                writes = int(raw.get("cache_creation_input_tokens", 0) or 0)
                usage = Usage(
                    input_tokens=fresh + cached + writes,
                    cached_input_tokens=cached,
                    cache_write_input_tokens=writes,
                    output_tokens=int(raw.get("output_tokens", 0) or 0),
                )
                raw_cost = event.get("total_cost_usd")
                cost = float(raw_cost) if raw_cost is not None else None
                if is_error:
                    event_error = final_text

        code, stderr, pid, timed_out = await self._run_jsonl(cmd, prompt, handle, on_event, on_process)
        if timed_out:
            return AgentResult(ok=False, error=f"Claude timed out after {self.timeout_seconds}s",
                               failure_kind="timeout", retry_at=time.time() + 60, pid=pid)
        if is_error or code != 0:
            error = event_error or stderr or final_text or f"claude exited with {code}"
            kind, retry_at = classify_error(error)
            return AgentResult(ok=False, error=error, failure_kind=kind, retry_at=retry_at,
                               session_id=sid, model=actual_model, usage=usage, cost=cost, pid=pid)
        return AgentResult(text=final_text, session_id=sid, model=actual_model, usage=usage,
                           cost=cost, decision=parse_decision(final_text),
                           findings=parse_findings(final_text), pid=pid)


class CodexAgent(BaseAgent):
    name = "Codex"
    role = "builder or reviewer"
    cli = "codex"

    async def run(
        self,
        prompt: str,
        session_id: str | None = None,
        on_event: EventCallback | None = None,
        model: str | None = None,
        effort: str | None = None,
        on_process: ProcessCallback | None = None,
        read_only: bool = False,
        allow_build: bool = False,
    ) -> AgentResult:
        if not self.available:
            return AgentResult(ok=False, error="codex CLI not found on PATH", failure_kind="fatal")

        # `read-only` is OS-sandbox enforced (verified: writes are rejected with
        # "writing is blocked by read-only sandbox"). `workspace-write` is normal.
        # `exec` options must precede `resume`; codex-cli 0.147 rejects `-s`
        # when the old adapter puts it after the subcommand.
        sandbox = "read-only" if read_only else "workspace-write"
        cmd = ["codex", "exec", "--json", "--sandbox", sandbox]
        if allow_build and not read_only:
            # workspace-write blocks network by default; opt in so `npm install` and
            # friends can reach the registry. Still confined to the workspace for writes.
            cmd += ["--config", "sandbox_workspace_write.network_access=true"]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--config", f'model_reasoning_effort="{effort}"']
        if session_id:
            cmd += ["resume", session_id, "-"]
        else:
            cmd.append("-")

        final_text = ""
        sid = session_id
        usage = Usage()
        event_errors: list[str] = []
        turn_failed = False

        def handle(line: str) -> None:
            nonlocal final_text, sid, usage, turn_failed
            if not line.startswith("{"):
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            etype = event.get("type")
            if etype == "thread.started":
                sid = event.get("thread_id") or sid
            elif etype == "item.completed":
                item = event.get("item", {}) or {}
                itype = item.get("type")
                if itype == "agent_message":
                    final_text = str(item.get("text", "") or final_text)
                    if on_event and item.get("text"):
                        on_event("text", str(item["text"]).strip())
                elif itype == "command_execution" and on_event:
                    on_event("tool", "$ " + _clean_codex_cmd(str(item.get("command", ""))))
                elif itype == "file_change" and on_event:
                    for change in item.get("changes", []) or []:
                        on_event("tool", f"editing {os.path.basename(change.get('path', ''))}")
            elif etype == "turn.completed":
                raw = event.get("usage", {}) or {}
                usage = Usage(
                    input_tokens=int(raw.get("input_tokens", 0) or 0),
                    cached_input_tokens=int(raw.get("cached_input_tokens", 0) or 0),
                    output_tokens=int(raw.get("output_tokens", 0) or 0),
                    reasoning_tokens=int(raw.get("reasoning_output_tokens", 0) or 0),
                )
            elif etype in ("turn.failed", "error"):
                turn_failed = True
                error = event.get("error") or event.get("message") or event
                event_errors.append(json.dumps(error, ensure_ascii=False) if isinstance(error, dict) else str(error))

        code, stderr, pid, timed_out = await self._run_jsonl(cmd, prompt, handle, on_event, on_process)
        if timed_out:
            return AgentResult(ok=False, error=f"Codex timed out after {self.timeout_seconds}s",
                               failure_kind="timeout", retry_at=time.time() + 60, pid=pid)
        if turn_failed or code != 0:
            error = "\n".join(event_errors) or stderr or final_text or f"codex exited with {code}"
            kind, retry_at = classify_error(error)
            return AgentResult(ok=False, error=error, failure_kind=kind, retry_at=retry_at,
                               session_id=sid, model=model, usage=usage, pid=pid)
        return AgentResult(text=final_text.strip(), session_id=sid, model=model,
                           usage=usage, decision=parse_decision(final_text),
                           findings=parse_findings(final_text), pid=pid)


REGISTRY = {"Claude": ClaudeAgent, "Codex": CodexAgent}


def build_agents(cwd: str, timeout_seconds: int = 1800) -> dict[str, BaseAgent]:
    return {name: cls(cwd, timeout_seconds=timeout_seconds) for name, cls in REGISTRY.items()}
