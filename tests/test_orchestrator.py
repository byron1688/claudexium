import asyncio
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

from agents import AgentResult, BaseAgent, Usage
import orchestrator
from orchestrator import Task, TaskManager


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout.strip()


class FakeAgent(BaseAgent):
    def __init__(self, name, cwd, edit_text="", decision="READY_FOR_REVIEW"):
        super().__init__(cwd, timeout_seconds=30)
        self.name = name
        self.edit_text = edit_text
        self.decision = decision
        self.prompts = []
        self.calls = 0
        self.last_read_only = None

    @property
    def available(self):
        return True

    async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
        self.calls += 1
        self.prompts.append(prompt)
        self.last_read_only = read_only
        if on_process:
            on_process(9000 + self.calls)
        # A read-only pass (the design gate) never writes — mirrors the adapter's
        # plan mode / read-only sandbox.
        if self.edit_text and not read_only:
            path = Path(self.cwd) / "file.txt"
            path.write_text(path.read_text() + self.edit_text)
        if on_process:
            on_process(None)
        # Long enough to pass the design-completeness check; carries the decision line.
        text = (
            f"## Result from {self.name}\n\n"
            "Approach: implement the requested change against the existing files, "
            "keeping the current structure and adding focused edits.\n"
            "Steps:\n1. Inspect the current code and tests.\n"
            "2. Make the minimal change that satisfies the goal.\n"
            "3. Run focused validation before handing off.\n\n"
            f"AGENTIC_DECISION: {self.decision}\n"
            f"AGENTIC_SUMMARY: {self.name} handoff"
        )
        return AgentResult(
            text=text,
            session_id=session_id or f"{self.name.lower()}-session",
            model=f"{self.name.lower()}-model",
            usage=Usage(input_tokens=100, cached_input_tokens=70, output_tokens=10),
            decision=self.decision,
        )


class SequenceAgent(FakeAgent):
    def __init__(self, name, cwd, decisions):
        super().__init__(name, cwd)
        self.decisions = list(decisions)

    async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
        self.decision = self.decisions[min(self.calls, len(self.decisions) - 1)]
        return await super().run(prompt, session_id, on_event, model, effort, on_process, read_only)


class RoleScriptAgent(BaseAgent):
    """Emits a scripted (decision, findings, edit) per call; writes unless read-only."""

    def __init__(self, name, cwd, script):
        super().__init__(cwd, timeout_seconds=30)
        self.name = name
        self.script = list(script)
        self.prompts = []
        self.calls = 0
        self.last_read_only = None

    @property
    def available(self):
        return True

    async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        self.prompts.append(prompt)
        self.last_read_only = read_only
        edit = step.get("edit")
        if edit and not read_only:
            p = Path(self.cwd) / "file.txt"
            p.write_text(p.read_text() + edit)
        return AgentResult(
            text=f"scripted {self.name}\nAGENTIC_DECISION: {step['decision']}\nAGENTIC_SUMMARY: s",
            session_id=session_id or f"{self.name.lower()}-session",
            model=f"{self.name.lower()}-model",
            usage=Usage(input_tokens=10),
            decision=step["decision"],
            findings=step.get("findings"),
        )


class DesignTextAgent(BaseAgent):
    """Returns a fixed design body (read-only pass) so plan parsing can be tested."""

    def __init__(self, name, cwd, text):
        super().__init__(cwd, timeout_seconds=30)
        self.name = name
        self.text = text
        self.prompts = []
        self.calls = 0
        self.last_read_only = None

    @property
    def available(self):
        return True

    async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
        self.calls += 1
        self.prompts.append(prompt)
        self.last_read_only = read_only
        return AgentResult(text=self.text, session_id="design-session",
                           model="design-model", usage=Usage(input_tokens=5), decision=None)


class GatedAgent(RoleScriptAgent):
    """A scripted agent whose turn blocks until an event is set, to model a
    still-running turn while another control action arrives."""

    def __init__(self, name, cwd, script):
        super().__init__(name, cwd, script)
        self.gate = asyncio.Event()

    async def run(self, *args, **kwargs):
        await self.gate.wait()
        self.gate.clear()
        return await super().run(*args, **kwargs)


class LimitedAgent(FakeAgent):
    async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
        self.calls += 1
        self.prompts.append(prompt)
        self.last_read_only = read_only
        return AgentResult(
            ok=False,
            error="usage limit reached; try again in 1 hour",
            failure_kind="rate_limit",
            retry_at=__import__("time").time() + 3600,
        )


class FailAfterEditAgent(FakeAgent):
    """Writes to the tree, spends tokens, then fails — the worst case for revert."""

    async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
        self.calls += 1
        path = Path(self.cwd) / "file.txt"
        path.write_text(path.read_text() + "failnote\n")
        return AgentResult(
            ok=False, error="crashed mid-turn", failure_kind="fatal",
            usage=Usage(input_tokens=456, output_tokens=7), cost=1.25,
        )


class OrchestratorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.tasks = self.root / "tasks"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        (self.repo / "file.txt").write_text("base\n")
        git(self.repo, "add", "file.txt")
        git(self.repo, "commit", "-qm", "base")

    def tearDown(self):
        self.temp.cleanup()

    async def make_task(self):
        # Simulates a task that starts halfway through existing work.
        (self.repo / "file.txt").write_text("base\npartial\n")
        task = Task(
            "demo", str(self.repo), "finish feature",
            initial_context="Claude and the user already chose approach B.",
            storage_root=str(self.tasks), max_rounds=8,
        )
        await task.initialize_repo()
        builder = FakeAgent("Claude", str(self.repo), "builder\n", "READY_FOR_REVIEW")
        reviewer = FakeAgent("Codex", str(self.repo), "review-fix\n", "DONE")
        task.agents = {"Claude": builder, "Codex": reviewer}
        return task, builder, reviewer

    async def test_half_finished_work_is_included_in_first_review_range(self):
        task, builder, reviewer = await self.make_task()
        head_tree = git(self.repo, "rev-parse", "HEAD^{tree}")
        self.assertEqual(task.review_base_tree, head_tree)

        build_result = await task.run_once("Claude", "builder")
        self.assertTrue(build_result.ok)
        self.assertEqual(task.next_role, "reviewer")
        self.assertIn("partial\nbuilder\n", (self.repo / "file.txt").read_text())

        review_result = await task.run_once("Codex", "reviewer")
        self.assertTrue(review_result.ok)
        self.assertEqual(task.status, "completed")
        prompt = reviewer.prompts[-1]
        self.assertIn(f"git diff {head_tree}", prompt)
        self.assertIn("review-fix", (self.repo / "file.txt").read_text())
        self.assertEqual(task.stats["Codex"]["input_tokens"], 100)
        self.assertEqual(task.stats["Codex"]["cached_input_tokens"], 70)

    async def test_safe_revert_reverses_only_last_agent_patch(self):
        task, _, _ = await self.make_task()
        await task.run_once("Claude", "builder")
        before_review = (self.repo / "file.txt").read_text()
        await task.run_once("Codex", "reviewer")

        ok, detail = await task.revert_last()
        self.assertTrue(ok, detail)
        self.assertEqual((self.repo / "file.txt").read_text(), before_review)
        self.assertIn("partial", before_review)

    async def test_revert_survives_patch_ending_in_blank_context_lines(self):
        # A diff whose trailing context is blank lines ends in " \n" lines; stripping
        # git output used to drop them and `git apply --reverse` rejected the patch.
        notes = self.repo / "notes.txt"
        notes.write_text("one\ntwo\nthree\n\n\n\n")
        task, _, _ = await self.make_task()

        class EditFirstLine(FakeAgent):
            async def run(self, prompt, *args, **kwargs):
                notes.write_text(notes.read_text().replace("one", "ONE", 1))
                return AgentResult(text="AGENTIC_DECISION: READY_FOR_REVIEW", decision="READY_FOR_REVIEW",
                                   session_id="s", usage=Usage())

        task.agents["Claude"] = EditFirstLine("Claude", str(self.repo))
        await task.run_once("Claude", "builder")
        ok, detail = await task.revert_last()
        self.assertTrue(ok, detail)
        self.assertEqual(notes.read_text(), "one\ntwo\nthree\n\n\n\n")

    async def test_revert_refuses_to_overwrite_external_edit(self):
        task, _, _ = await self.make_task()
        await task.run_once("Claude", "builder")
        with (self.repo / "file.txt").open("a") as handle:
            handle.write("external\n")
        ok, detail = await task.revert_last()
        self.assertFalse(ok)
        self.assertIn("refusing", detail)
        self.assertIn("external", (self.repo / "file.txt").read_text())

    async def test_model_change_rotates_only_that_provider_session(self):
        task, _, _ = await self.make_task()
        task.sessions["Claude"] = "old"
        task.sessions["Codex"] = "keep"
        task.set_model("Claude", "new-model")
        self.assertIsNone(task.sessions["Claude"])
        self.assertEqual(task.sessions["Codex"], "keep")

    async def test_rejected_directed_turn_does_not_persist_a_ghost_message(self):
        task, _, _ = await self.make_task()
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        task.status = "running"
        before_messages = list(task.messages)
        before_discussion = Path(task.discussion_path).read_text()

        started = manager.start_once(
            task.id,
            agent_name="Claude",
            extra="fix this",
            user_message="@Claude fix this",
        )

        self.assertFalse(started)
        self.assertEqual(task.messages, before_messages)
        self.assertEqual(Path(task.discussion_path).read_text(), before_discussion)

    async def test_schema_v1_state_migrates(self):
        legacy_dir = self.tasks / "legacy"
        legacy_dir.mkdir(parents=True)
        state = {
            "id": "legacy", "repo_path": str(self.repo), "instruction": "old",
            "phase": "design", "round": 2,
            "sessions": {"Claude": "a", "Codex": None},
            "checkpoints": ["abc123"],
            "stats": {"Claude": {"tokens_in": 30, "tokens_out": 4, "ctx_used": 10}},
            "messages": [],
        }
        (legacy_dir / "state.json").write_text(json.dumps(state))
        manager = TaskManager(str(self.tasks))
        loaded = manager.get("legacy")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.stats["Claude"]["input_tokens"], 30)
        self.assertFalse(loaded.checkpoints[0]["revertible"])

    async def test_auto_mode_substitutes_builder_but_waits_for_independent_reviewer(self):
        # Claude is limited, so Codex substitutes as builder. Codex must NOT then
        # review its own change — the loop waits for Claude to review independently.
        task, _, _ = await self.make_task()
        limited = LimitedAgent("Claude", str(self.repo))
        substitute = SequenceAgent("Codex", str(self.repo), ["READY_FOR_REVIEW", "DONE"])
        task.agents = {"Claude": limited, "Codex": substitute}
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        self.assertTrue(manager.start_auto(task.id))
        for _ in range(100):
            if task.status == "waiting_quota":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(task.status, "waiting_quota")
        self.assertEqual(task.next_role, "reviewer")
        self.assertEqual(substitute.calls, 1)  # built once, did not self-review
        self.assertEqual(task.provider_states["Claude"]["status"], "rate_limited")
        await manager.pause(task.id)
        await manager.shutdown()

    async def test_failed_turn_checkpoints_its_edits_and_counts_usage(self):
        task, _, _ = await self.make_task()
        task.agents["Claude"] = FailAfterEditAgent("Claude", str(self.repo))
        result = await task.run_once("Claude", "builder")
        self.assertFalse(result.ok)
        # the failing agent's edit is captured as a revertible checkpoint...
        self.assertTrue(any(c["changed"] and c["revertible"] for c in task.checkpoints))
        self.assertIn("failnote", (self.repo / "file.txt").read_text())
        # ...its tokens and cost are counted, not dropped...
        self.assertEqual(task.stats["Claude"]["input_tokens"], 456)
        self.assertEqual(task.stats["Claude"]["output_tokens"], 7)
        self.assertAlmostEqual(task.stats["Claude"]["cost"], 1.25)
        # ...and the partial work can be safely reverted.
        ok, detail = await task.revert_last()
        self.assertTrue(ok, detail)
        self.assertNotIn("failnote", (self.repo / "file.txt").read_text())

    async def test_shutdown_preserves_auto_mode_so_restart_resumes(self):
        task, _, _ = await self.make_task()
        task.agents = {
            "Claude": LimitedAgent("Claude", str(self.repo)),
            "Codex": LimitedAgent("Codex", str(self.repo)),
        }
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        manager.start_auto(task.id)
        for _ in range(100):
            if task.status == "waiting_quota":
                break
            await asyncio.sleep(0.02)
        self.assertTrue(task.auto_mode)
        await manager.shutdown()  # graceful shutdown, e.g. manage.sh restart
        self.assertTrue(task.auto_mode, "shutdown must not clear auto_mode")
        # a fresh manager loading from disk sees a resumable task
        reloaded = TaskManager(str(self.tasks))
        rt = reloaded.get(task.id)
        self.assertTrue(rt.auto_mode)
        self.assertNotIn(rt.status, ("completed", "blocked"))

    async def test_stale_plan_after_approval_is_absorbed_and_build_continues(self):
        task, builder, _ = await self.make_task()
        await task.run_design()
        ok, _ = await task.approve_design()
        self.assertTrue(ok)
        self.assertEqual(task.phase, "work")
        approved = task.design_approved_digest
        # someone edits the repo after approval but before the first build
        with (self.repo / "file.txt").open("a") as handle:
            handle.write("post-approval edit\n")
        result = await task.run_once("Claude", "builder")
        # drift is absorbed, not fatal: the build runs and the plan stays approved
        self.assertTrue(result.ok)
        self.assertEqual(task.phase, "work")
        self.assertFalse(task.in_design_gate)
        self.assertEqual(task.design_approved_digest, approved)
        # the external edit was captured as a safe, revertible checkpoint
        self.assertTrue(any(c.get("agent") == "external" and c.get("revertible")
                            for c in task.checkpoints))
        # and the builder was told to look at the external change
        self.assertIn("edited outside the loop", builder.prompts[-1])
        self.assertIsNone(task.pending_drift_note)  # consumed by the turn

    async def test_staleness_flag_survives_an_unavailable_provider_attempt(self):
        task, _, _ = await self.make_task()
        await task.run_design()
        await task.approve_design()
        self.assertTrue(task.design_needs_base_check)
        now = __import__("time").time()
        for name in ("Claude", "Codex"):
            task.provider_states[name].update({"status": "rate_limited", "retry_at": now + 3600})
        result = await task.run_once()  # auto-select finds nobody available
        self.assertFalse(result.ok)
        # the check must not be consumed by a turn that never ran
        self.assertTrue(task.design_needs_base_check)

    async def test_restart_recovers_interrupted_turn_edits_as_checkpoint(self):
        task, _, _ = await self.make_task()
        await task.run_once("Claude", "builder")  # one durable checkpoint boundary
        # simulate a turn interrupted mid-write: baseline marked, edit on disk, persisted
        task.active_before_tree = await task._snapshot_tree()
        p = self.repo / "file.txt"
        p.write_text(p.read_text() + "cancelled-edit\n")
        task._save()
        # a fresh server load recovers before resuming
        reloaded = TaskManager(str(self.tasks))
        await reloaded.resume_pending()
        rt = reloaded.get(task.id)
        self.assertIsNone(rt.active_before_tree)
        self.assertTrue(rt.checkpoints[-1]["changed"] and rt.checkpoints[-1]["revertible"])
        ok, detail = await rt.revert_last()
        self.assertTrue(ok, detail)
        self.assertNotIn("cancelled-edit", p.read_text())
        await reloaded.shutdown()

    async def test_auto_mode_waits_when_both_providers_are_limited(self):
        task, _, _ = await self.make_task()
        task.agents = {
            "Claude": LimitedAgent("Claude", str(self.repo)),
            "Codex": LimitedAgent("Codex", str(self.repo)),
        }
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        manager.start_auto(task.id)
        for _ in range(100):
            if task.status == "waiting_quota":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(task.status, "waiting_quota")
        self.assertTrue(task.auto_mode)
        await manager.pause(task.id)
        await asyncio.sleep(0)
        self.assertFalse(task.auto_mode)
        self.assertEqual(task.status, "paused")
        await manager.shutdown()


    async def test_design_gate_awaits_approval_then_enters_build_loop(self):
        task, builder, _ = await self.make_task()
        before = (self.repo / "file.txt").read_text()

        result = await task.run_design()
        self.assertTrue(result.ok)
        self.assertEqual(task.phase, "awaiting_design_approval")
        self.assertTrue(task.in_design_gate)
        self.assertEqual(task.design_agent, "Claude")
        self.assertTrue(builder.last_read_only, "design pass must run read-only")
        self.assertEqual(len(task.design_digest or ""), 64)
        self.assertTrue(task.repo_tree_at_design)
        # artifact written under the task dir, never into the target repo
        self.assertTrue(os.path.isfile(task.design_artifact_path))
        self.assertFalse((self.repo / "DESIGN.md").exists())
        self.assertEqual((self.repo / "file.txt").read_text(), before)

        # building is blocked until the human approves
        blocked = await task.run_once("Claude", "builder")
        self.assertFalse(blocked.ok)
        self.assertIn("design gate", blocked.error)

        # Approving must push a fresh state to subscribers so the UI leaves the gate.
        queue = task.subscribe()
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)
        self.assertEqual(task.phase, "work")
        self.assertEqual(task.design_approved_digest, task.design_digest)
        emitted = []
        while not queue.empty():
            emitted.append(queue.get_nowait().get("type"))
        self.assertIn("state", emitted)

        built = await task.run_once("Claude", "builder")
        self.assertTrue(built.ok)
        self.assertEqual(task.next_role, "reviewer")
        self.assertIn("APPROVED DESIGN CONTRACT", builder.prompts[-1])
        self.assertIn(task.design_text, builder.prompts[-1])
        self.assertIn(task.design_approved_digest, builder.prompts[-1])

    async def test_approved_design_is_reinjected_for_resumed_builder_reviewer_and_fixer(self):
        task, builder, reviewer = await self.make_task()
        await task.run_design()
        contract_marker = "unique approved architecture: queue writes before indexing"
        task.design_text += f"\n\n## Required architecture\n{contract_marker}\n"
        task.design_digest = hashlib.sha256(task.design_text.encode("utf-8")).hexdigest()
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)

        # Even resumed sessions receive the full contract again; session memory is
        # an optimisation, never the source of truth for the approved design.
        task.sessions = {"Claude": "old-claude", "Codex": "old-codex"}
        task.session_turns = {"Claude": 1, "Codex": 1}
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        for prompt in (builder.prompts[-1], reviewer.prompts[-1]):
            self.assertIn(contract_marker, prompt)
            self.assertIn("overrides stale assumptions", prompt)

        task.status = "idle"
        task.next_role = "fixer"
        task.open_findings = [{
            "id": "f1", "severity": "high", "file": "file.txt",
            "note": "contract requirement missing", "status": "open",
        }]
        await task.run_once("Claude", "fixer")
        self.assertIn(contract_marker, builder.prompts[-1])

    async def test_design_approval_resets_pre_design_cli_sessions(self):
        task, _, _ = await self.make_task()
        task.sessions = {"Claude": "stale-c", "Codex": "stale-x"}
        task.session_turns = {"Claude": 2, "Codex": 3}
        await task.run_design()
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)
        self.assertEqual(task.sessions, {"Claude": None, "Codex": None})
        self.assertEqual(task.session_turns, {"Claude": 0, "Codex": 0})

    async def test_reloaded_task_injects_persisted_approved_design(self):
        task, _, _ = await self.make_task()
        await task.run_design()
        marker = "persist this exact approved storage boundary"
        task.design_text += f"\n\n## Persistence contract\n{marker}\n"
        task.design_digest = hashlib.sha256(task.design_text.encode("utf-8")).hexdigest()
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)

        manager = TaskManager(str(self.tasks))
        reloaded = manager.tasks[task.id]
        builder = FakeAgent("Claude", str(self.repo), "continued\n", "READY_FOR_REVIEW")
        reviewer = FakeAgent("Codex", str(self.repo), "", "REVIEW_PASS")
        reloaded.agents = {"Claude": builder, "Codex": reviewer}
        result = await reloaded.run_once("Claude", "builder")

        self.assertTrue(result.ok)
        self.assertIn(marker, builder.prompts[-1])
        self.assertIn(reloaded.design_approved_digest, builder.prompts[-1])
        await manager.shutdown()

    async def test_changed_approved_design_blocks_before_agent_runs(self):
        task, builder, _ = await self.make_task()
        await task.run_design()
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)
        task.design_text += "\nunauthorized mutation"

        result = await task.run_once("Claude", "builder")
        self.assertFalse(result.ok)
        self.assertEqual(task.status, "blocked")
        self.assertEqual(builder.calls, 1, "only the earlier design pass should have run")
        self.assertIn("integrity check failed", result.error)

    async def test_design_reject_threads_feedback_into_next_pass(self):
        task, builder, _ = await self.make_task()
        await task.run_design()
        queue = task.subscribe()
        ok, _ = task.reject_design("cover the error path with a test")
        self.assertTrue(ok)
        self.assertEqual(task.phase, "designing")
        self.assertIsNone(task.design_approved_digest)
        emitted = []
        while not queue.empty():
            emitted.append(queue.get_nowait().get("type"))
        self.assertIn("state", emitted)

        await task.run_design()
        self.assertIn("cover the error path with a test", builder.prompts[-1])
        self.assertEqual(task.phase, "awaiting_design_approval")
        self.assertEqual(task.design_feedback, "")  # cleared after a successful pass

    async def test_design_approval_absorbs_drift_and_proceeds(self):
        task, _, _ = await self.make_task()
        await task.run_design()
        with (self.repo / "file.txt").open("a") as handle:
            handle.write("edited after design\n")
        ok, detail = await task.approve_design()
        # drift since the design was produced no longer walls off approval
        self.assertTrue(ok, detail)
        self.assertEqual(task.phase, "work")
        # the pre-approval edit is captured and staged for the builder to reconcile
        self.assertTrue(any(c.get("agent") == "external" for c in task.checkpoints))
        self.assertIsNotNone(task.pending_drift_note)

    async def test_manager_guards_block_building_inside_the_gate(self):
        task, _, _ = await self.make_task()
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        await task.run_design()
        self.assertFalse(manager.start_once(task.id, agent_name="Claude"))
        self.assertFalse(manager.start_auto(task.id))

    async def test_snapshot_ignores_os_metadata(self):
        (self.repo / ".DS_Store").write_bytes(b"metadata-A")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ds")
        task, _, _ = await self.make_task()
        s1 = await task._snapshot_tree()
        (self.repo / ".DS_Store").write_bytes(b"metadata-B-rewritten-by-finder")
        self.assertEqual(await task._snapshot_tree(), s1, ".DS_Store churn must not look like a change")
        (self.repo / "file.txt").write_text("a real change\n")
        self.assertNotEqual(await task._snapshot_tree(), s1)

    def test_design_completeness_rejects_path_or_stub(self):
        ok, _ = Task._design_is_complete("Design plan written to ~/.claude/plans/abc123.md")
        self.assertFalse(ok)
        ok, _ = Task._design_is_complete("looks good")
        self.assertFalse(ok)
        full = "# Design\n\n## Approach\n" + "\n".join(f"- step {i}: detailed action to take here" for i in range(20))
        ok, _ = Task._design_is_complete(full)
        self.assertTrue(ok)

    async def test_incomplete_design_stays_in_designing(self):
        task, _, _ = await self.make_task()

        class PathOnly(FakeAgent):
            async def run(self, *a, **k):
                self.calls += 1
                return AgentResult(text="Design written to ~/.claude/plans/x.md",
                                   usage=Usage(input_tokens=1, output_tokens=1))

        task.agents["Claude"] = PathOnly("Claude", str(self.repo))
        await task.run_design()
        self.assertEqual(task.phase, "designing")
        self.assertNotEqual(task.phase, "awaiting_design_approval")
        self.assertTrue(task.design_feedback)  # guidance recorded for the next pass

    async def test_new_task_defaults_to_design_and_skip_bypasses_it(self):
        manager = TaskManager(str(self.tasks))
        calls = []
        manager.start_design = lambda tid, **k: calls.append(("design", tid)) or True
        manager.start_auto = lambda tid: calls.append(("auto", tid)) or True
        t1 = await manager.create(str(self.repo), "design by default")
        self.assertEqual(calls, [("design", t1.id)])
        calls.clear()
        t2 = await manager.create(str(self.repo), "skip it", skip_design=True, auto_mode=True)
        self.assertEqual(calls, [("auto", t2.id)])

    def test_parse_findings_and_new_decisions(self):
        from agents import parse_findings, parse_decision
        text = (
            "AGENTIC_FINDINGS:\n"
            "- [high] app/main.py: missing null check on request body\n"
            "- [low] utils.py: typo in docstring\n"
            "AGENTIC_DECISION: NEEDS_FIX\n"
        )
        f = parse_findings(text)
        self.assertEqual([x["severity"] for x in f], ["high", "low"])
        self.assertEqual(f[0]["file"], "app/main.py")
        self.assertEqual(f[0]["status"], "open")
        self.assertEqual(parse_decision(text), "NEEDS_FIX")
        self.assertEqual(parse_decision("AGENTIC_DECISION: REVIEW_PASS"), "REVIEW_PASS")
        self.assertEqual(parse_findings("AGENTIC_FINDINGS: none"), [])

    async def test_reviewer_findings_route_through_fixer_to_pass(self):
        task, _, _ = await self.make_task()
        finding = [{"id": "f1", "severity": "high", "file": "file.txt",
                    "note": "off-by-one in loop", "status": "open"}]
        builder = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "READY_FOR_REVIEW", "edit": "impl\n"},   # builder turn
            {"decision": "FIXED", "edit": "fix\n"},               # fixer turn
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [
            {"decision": "NEEDS_FIX", "findings": finding},       # first review
            {"decision": "REVIEW_PASS"},                          # re-review passes
        ])
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")
        self.assertEqual(task.next_role, "reviewer")

        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.next_role, "fixer")           # findings route to a fixer
        self.assertEqual(len(task.open_findings), 1)
        self.assertEqual(task.fix_rounds, 1)

        await task.run_once("Claude", "fixer")
        self.assertIn("off-by-one in loop", builder.prompts[-1])  # fixer sees the finding
        self.assertEqual(task.next_role, "reviewer")             # hands back to reviewer
        self.assertTrue(all(f["status"] == "fixed" for f in task.open_findings))

        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.status, "completed")
        self.assertEqual(task.open_findings, [])
        self.assertEqual(task.fix_rounds, 0)

    async def test_review_fix_non_convergence_blocks(self):
        task, _, _ = await self.make_task()
        task.max_fix_rounds = 2
        finding = [{"id": "f1", "severity": "high", "file": "file.txt",
                    "note": "still broken", "status": "open"}]
        builder = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "READY_FOR_REVIEW", "edit": "impl\n"},
            {"decision": "FIXED", "edit": "try\n"},
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [
            {"decision": "NEEDS_FIX", "findings": finding},   # never satisfied
        ])
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")
        for _ in range(3):                     # reviewer -> fixer, repeated
            await task.run_once("Codex", "reviewer")
            if task.status == "blocked":
                break
            await task.run_once("Claude", "fixer")
        self.assertEqual(task.status, "blocked")
        self.assertFalse(task.auto_mode)
        self.assertGreater(task.fix_rounds, task.max_fix_rounds)

    def test_parse_plan_tasks_is_verbatim_and_validator_catches_defects(self):
        # The parser preserves exactly what was written — duplicates and dangling
        # deps are NOT silently dropped; the validator is what rejects them.
        text = (
            "AGENTIC_TASKS:\n"
            "- t1 [small] deps=() : Scaffold the config loader\n"
            "- t2 [medium] deps=(t1) : Wire the /health endpoint\n"
            "- t3 [large] deps=(t1, t2) : Add the payment webhook\n"
        )
        tasks = Task._parse_plan_tasks(text)
        self.assertEqual([t["id"] for t in tasks], ["t1", "t2", "t3"])
        self.assertEqual(tasks[2]["deps"], ["t1", "t2"])
        self.assertTrue(Task._plan_block_present(text))
        self.assertFalse(Task._plan_block_present("no block here"))
        ok, _ = Task._validate_plan(tasks)
        self.assertTrue(ok)

        def node(i, deps):
            return {"id": i, "title": i, "risk": "small", "deps": deps,
                    "status": "pending", "findings": [], "fix_rounds": 0}

        # duplicate ids
        self.assertFalse(Task._validate_plan([node("t1", []), node("t1", [])])[0])
        # dangling dependency
        self.assertFalse(Task._validate_plan([node("t1", ["ghost"])])[0])
        # self dependency
        self.assertFalse(Task._validate_plan([node("t1", ["t1"])])[0])
        # 2-cycle
        self.assertFalse(Task._validate_plan([node("a", ["b"]), node("b", ["a"])])[0])
        # no root (every node has a dep)
        self.assertFalse(Task._validate_plan([node("a", ["b"]), node("b", ["c"]), node("c", ["a"])])[0])
        # empty
        self.assertFalse(Task._validate_plan([])[0])

    async def _plan_task(self, nodes):
        task, _, _ = await self.make_task()
        task.phase = "work"
        task.plan_tasks = [dict(n) for n in nodes]
        first = task._ready_nodes()[0]
        first["status"] = "active"
        task.active_task_id = first["id"]
        task.next_role = "builder"
        return task

    async def test_plan_runs_nodes_in_dependency_order_to_completion(self):
        node = lambda i, deps: {"id": i, "title": f"do {i}", "risk": "small",
                                "deps": deps, "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node("t1", []), node("t2", ["t1"])])
        builder = RoleScriptAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}])
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")     # build t1
        self.assertIn("do t1", builder.prompts[-1])  # builder is scoped to the node
        await task.run_once("Codex", "reviewer")     # pass t1 -> activate t2
        self.assertEqual(task._node("t1")["status"], "done")
        self.assertEqual(task.active_task_id, "t2")

        await task.run_once("Claude", "builder")     # build t2
        await task.run_once("Codex", "reviewer")     # pass t2 -> all done
        self.assertEqual(task._node("t2")["status"], "done")
        self.assertEqual(task.status, "completed")
        self.assertIsNone(task.active_task_id)

    async def test_finished_plan_refuses_auto_run_until_a_node_is_reopened(self):
        node = {"id": "t1", "title": "do t1", "risk": "small",
                "deps": [], "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node])
        builder = RoleScriptAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}])
        task.agents = {"Claude": builder, "Codex": reviewer}
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.status, "completed")
        self.assertTrue(task.state()["work_finished"])

        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        self.assertFalse(manager.start_auto(task.id))
        task.add_user_message("one more thing")     # a chat reply alone doesn't reopen work
        self.assertFalse(manager.start_auto(task.id))
        await asyncio.sleep(0.05)
        self.assertEqual(reviewer.calls, 1)          # no extra paid reviewer turn
        self.assertFalse(task.auto_mode)

        ok, _ = await task.reactivate_node("t1")
        self.assertTrue(ok)
        self.assertFalse(task.work_finished)         # reopened explicitly -> runnable again
        await manager.shutdown()

    async def test_request_after_completion_starts_a_follow_up_build_not_a_review(self):
        node = {"id": "t1", "title": "do t1", "risk": "small",
                "deps": [], "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node])
        builder = RoleScriptAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}])
        task.agents = {"Claude": builder, "Codex": reviewer}
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.status, "completed")
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task

        # A bare Run has nothing to work on: refused, no paid turn, status untouched.
        self.assertFalse(manager.start_once(task.id, agent_name="Codex", role="reviewer"))
        refused = await task.run_once("Codex", "reviewer")
        self.assertFalse(refused.ok)
        self.assertEqual((reviewer.calls, task.status), (1, "completed"))

        # A typed request opens follow-up f1 as a BUILDER turn from the current tree.
        accepted_tree = await task._snapshot_tree()
        self.assertTrue(manager.start_once(task.id, agent_name="Claude", extra="also add dark mode",
                                           user_message="@Claude also add dark mode"))
        await manager.runners[task.id]
        self.assertIn("Role: BUILDER", builder.prompts[-1])
        self.assertIn("also add dark mode", builder.prompts[-1])
        follow = task._node("f1")
        self.assertEqual((follow["status"], task.active_task_id, task.next_role), ("active", "f1", "reviewer"))
        self.assertEqual(task.review_base_tree, accepted_tree)   # review covers only the follow-up
        self.assertIsNone(task.auto_block_reason)                # and Auto Run may drive it

        await task.run_once("Codex", "reviewer")
        self.assertIn(f"git diff {accepted_tree} ", reviewer.prompts[-1])
        self.assertEqual((follow["status"], task.status), ("done", "completed"))
        await manager.shutdown()

    async def test_follow_up_on_a_plan_less_task_and_revert_removes_it(self):
        task, _, _ = await self.make_task()
        builder = FakeAgent("Claude", str(self.repo), "b\n", "READY_FOR_REVIEW")
        task.agents = {"Claude": builder, "Codex": FakeAgent("Codex", str(self.repo), "", "REVIEW_PASS")}
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.status, "completed")
        task.add_user_message("thanks")                  # chatting does not reopen the work
        self.assertTrue(task.work_finished)

        result = await task.run_once("Claude", None, "also add dark mode")
        self.assertTrue(result.ok)
        self.assertIn("Role: BUILDER", builder.prompts[-1])
        self.assertEqual((task.next_role, task.work_finished), ("reviewer", False))

        ok, _ = await task.revert_last()                 # undo the follow-up turn entirely
        self.assertTrue(ok)
        self.assertEqual(task.plan_tasks, [])
        self.assertEqual(task.status, "completed")       # back to finished, not half-open
        self.assertTrue(task.work_finished)

    async def test_blocked_plan_with_nothing_runnable_refuses_auto_run(self):
        node = lambda i, deps: {"id": i, "title": f"do {i}", "risk": "small",
                                "deps": deps, "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node("t1", []), node("t2", ["t1"])])
        builder = RoleScriptAgent("Claude", str(self.repo), [{"decision": "BLOCKED"}])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}])
        task.agents = {"Claude": builder, "Codex": reviewer}
        await task.run_once("Claude", "builder")      # t1 blocks; t2 is unreachable
        self.assertEqual(task.status, "blocked")
        self.assertIn("blocked sub-task", task.state()["auto_block_reason"])

        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        self.assertFalse(manager.start_auto(task.id))
        await asyncio.sleep(0.05)
        self.assertEqual(reviewer.calls, 0)           # no paid turn with nothing to do
        self.assertFalse(task.auto_mode)

        ok, _ = await task.reactivate_node("t1")
        self.assertTrue(ok)
        self.assertIsNone(task.auto_block_reason)     # reopened -> runnable again
        await manager.shutdown()

    async def test_auto_run_publishes_final_state_at_round_limit(self):
        task, _, _ = await self.make_task()
        task.max_rounds = 1
        queue = task.subscribe()
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        self.assertTrue(manager.start_auto(task.id))
        await asyncio.wait_for(manager.runners[task.id], timeout=10)
        states = []
        while not queue.empty():
            event = queue.get_nowait()
            if event.get("type") == "state":
                states.append(event["state"])
        self.assertEqual(states[-1]["status"], "paused")
        self.assertFalse(states[-1]["auto_mode"])
        await manager.shutdown()

    async def test_clearing_a_provider_limit_wakes_a_quota_wait(self):
        task, _, _ = await self.make_task()
        task.agents = {
            "Claude": LimitedAgent("Claude", str(self.repo)),
            "Codex": LimitedAgent("Codex", str(self.repo)),
        }
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task
        manager.start_auto(task.id)
        for _ in range(100):
            if task.status == "waiting_quota":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(task.status, "waiting_quota")   # parked for ~1 hour

        fresh = FakeAgent("Claude", str(self.repo), "b\n", "READY_FOR_REVIEW")
        task.agents["Claude"] = fresh
        task.provider_states["Claude"].update({"status": "available", "retry_at": None, "error": None})
        task.wake()                                       # what the retry-provider action does
        for _ in range(100):
            if fresh.calls:
                break
            await asyncio.sleep(0.02)
        self.assertGreaterEqual(fresh.calls, 1)           # resumed now, not at retry_at
        runner = manager.runners[task.id]
        await manager.pause(task.id)                      # pause also ends the next quota wait
        await asyncio.wait_for(runner, timeout=10)
        self.assertFalse(task.auto_mode)
        await manager.shutdown()

    async def test_blocked_node_is_skipped_and_reachable_nodes_still_run(self):
        node = lambda i, deps: {"id": i, "title": f"do {i}", "risk": "small",
                                "deps": deps, "status": "pending", "findings": [], "fix_rounds": 0}
        # t2 depends on t1; t3 is independent. t1 blocks -> t2 unreachable, t3 still runs.
        task = await self._plan_task([node("t1", []), node("t2", ["t1"]), node("t3", [])])
        builder = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "BLOCKED"},                       # t1 blocks
            {"decision": "READY_FOR_REVIEW", "edit": "b\n"},  # t3 builds
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}])
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")   # t1 -> blocked -> skip to t3
        self.assertEqual(task._node("t1")["status"], "blocked")
        self.assertEqual(task.active_task_id, "t3")

        await task.run_once("Claude", "builder")   # build t3
        await task.run_once("Codex", "reviewer")   # pass t3 -> nothing runnable left
        self.assertEqual(task._node("t3")["status"], "done")
        self.assertEqual(task._node("t2")["status"], "pending")  # never reachable
        self.assertEqual(task.status, "blocked")                 # halts for a human
        self.assertFalse(task.auto_mode)

    async def test_approve_binds_proposed_dag_and_activates_first_node(self):
        task, _, _ = await self.make_task()
        await task.run_design()
        task.proposed_tasks = Task._parse_plan_tasks(
            "AGENTIC_TASKS:\n- a [small] deps=() : first\n- b [medium] deps=(a) : second\n"
        )
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)
        self.assertEqual([t["id"] for t in task.plan_tasks], ["a", "b"])
        self.assertEqual(task.active_task_id, "a")             # only the dep-free node is ready
        self.assertEqual(task._node("a")["status"], "active")
        self.assertEqual(task._node("b")["status"], "pending")
        # small: build+review+1 fix pair = 4; medium: 2 + 2*2 = 6 -> raised from 8 to 10
        self.assertEqual(task.max_rounds, 10)

    async def test_approval_never_lowers_a_human_set_round_limit(self):
        task, _, _ = await self.make_task()
        task.max_rounds = 50
        await task.run_design()
        task.proposed_tasks = Task._parse_plan_tasks("AGENTIC_TASKS:\n- a [small] deps=() : first\n")
        ok, detail = await task.approve_design()
        self.assertTrue(ok, detail)
        self.assertEqual(task.max_rounds, 50)

    async def test_set_max_rounds_validates_and_persists(self):
        task, _, _ = await self.make_task()
        self.assertTrue(task.set_max_rounds("40")[0])
        self.assertEqual(task.max_rounds, 40)
        self.assertFalse(task.set_max_rounds("0")[0])
        self.assertFalse(task.set_max_rounds("999")[0])
        self.assertFalse(task.set_max_rounds("lots")[0])
        self.assertEqual(task.max_rounds, 40)
        self.assertEqual(json.loads(Path(task.state_path).read_text())["max_rounds"], 40)

    async def test_duplicate_review_of_unchanged_tree_is_skipped(self):
        finding = [{"id": "f1", "severity": "high", "file": "file.txt", "note": "bug", "status": "open"}]
        task, _, _ = await self.make_task()
        builder = RoleScriptAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "NEEDS_FIX", "findings": finding}])
        task.agents = {"Claude": builder, "Codex": reviewer}
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertEqual((task.next_role, reviewer.calls), ("fixer", 1))

        round_before = task.round
        result = await task.run_once("Codex", "reviewer")      # same tree, no new instruction
        self.assertTrue(result.ok)
        self.assertEqual(reviewer.calls, 1)                     # no provider turn spent
        self.assertEqual(task.round, round_before)
        self.assertEqual(task.next_role, "fixer")

        await task.run_once("Codex", "reviewer", extra="look again at the parser")
        self.assertEqual(reviewer.calls, 2)                     # an explicit ask still runs

    async def test_fixer_that_changes_nothing_stops_for_a_human(self):
        finding = [{"id": "f1", "severity": "high", "file": "file.txt", "note": "bug", "status": "open"}]
        task, _, _ = await self.make_task()
        writer = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "READY_FOR_REVIEW", "edit": "b\n"},
            {"decision": "FIXED"},                              # claims a fix, edits nothing
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "NEEDS_FIX", "findings": finding}])
        task.agents = {"Claude": writer, "Codex": reviewer}
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        await task.run_once("Claude", "fixer")
        self.assertEqual(task.next_role, "reviewer")
        result = await task.run_once("Codex", "reviewer")
        self.assertFalse(result.ok)
        self.assertEqual(reviewer.calls, 1)
        self.assertEqual(task.status, "blocked")
        self.assertIn("no changes", task.messages[-1].text)

    async def test_noop_fixer_blocks_only_its_node_and_plan_continues(self):
        node = lambda i: {"id": i, "title": f"do {i}", "risk": "medium", "deps": [],
                          "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node("t1"), node("t2")])
        finding = [{"id": "f1", "severity": "high", "file": "file.txt", "note": "bug", "status": "open"}]
        task.agents = {
            "Claude": RoleScriptAgent("Claude", str(self.repo), [
                {"decision": "READY_FOR_REVIEW", "edit": "b\n"}, {"decision": "FIXED"}]),
            "Codex": RoleScriptAgent("Codex", str(self.repo), [{"decision": "NEEDS_FIX", "findings": finding}]),
        }
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        await task.run_once("Claude", "fixer")                 # claims FIXED, edits nothing
        await task.run_once("Codex", "reviewer")               # skipped: same tree
        self.assertEqual(task.agents["Codex"].calls, 1)
        self.assertEqual(task._node("t1")["status"], "blocked")
        self.assertTrue(task._node("t1")["findings"])          # unresolved findings kept
        self.assertEqual(task.active_task_id, "t2")            # independent work continues
        self.assertNotEqual(task.status, "blocked")
        self.assertEqual(task.next_role, "builder")

    async def test_concurrent_creates_with_same_instruction_get_distinct_tasks(self):
        manager = TaskManager(str(self.tasks))
        manager.start_design = lambda *args, **kwargs: True
        first, second = await asyncio.gather(
            manager.create(str(self.repo), "same goal"),
            manager.create(str(self.repo), "same goal"),
        )
        self.assertNotEqual(first.id, second.id)
        self.assertIs(manager.get(first.id), first)
        self.assertIs(manager.get(second.id), second)
        self.assertNotEqual(first.workdir, second.workdir)
        self.assertEqual(len(TaskManager(str(self.tasks)).list()), 2)   # both survive a reload

    async def test_prompt_matches_build_command_policy(self):
        task, builder, _ = await self.make_task()
        await task.run_once("Claude", "builder")
        self.assertIn("foreground", builder.prompts[-1])
        self.assertIn("could NOT be compiled or tested", builder.prompts[-1])
        task.set_build_commands(True)
        task.next_role = "builder"
        await task.run_once("Claude", "builder")
        self.assertIn("run the project's relevant typecheck/build/tests", builder.prompts[-1])

    async def test_set_task_risk_and_skip_advance_the_plan(self):
        node = lambda i: {"id": i, "title": f"do {i}", "risk": "small",
                          "deps": [], "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node("t1"), node("t2")])
        ok, _ = task.set_task_risk("t1", "large")
        self.assertTrue(ok)
        self.assertEqual(task._node("t1")["risk"], "large")
        self.assertFalse(task.set_task_risk("t1", "bogus")[0])
        self.assertFalse(task.set_task_risk("nope", "small")[0])

        self.assertEqual(task.active_task_id, "t1")
        ok, _ = await task.skip_task_node("t1")
        self.assertTrue(ok)
        self.assertEqual(task._node("t1")["status"], "blocked")   # skipped -> blocked
        self.assertEqual(task.active_task_id, "t2")               # scheduler moved on
        self.assertEqual(task._node("t2")["status"], "active")
        self.assertFalse((await task.skip_task_node("nope"))[0])


    # ---- review-cycle correctness (P1.1 / P1.2 / P2.1) -------------------

    async def test_re_review_after_fix_sees_a_nonempty_accumulated_diff(self):
        task, _, _ = await self.make_task()
        finding = [{"id": "f1", "severity": "high", "file": "file.txt",
                    "note": "bug", "status": "open"}]
        builder = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "READY_FOR_REVIEW", "edit": "impl\n"},
            {"decision": "FIXED", "edit": "fix\n"},
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [
            {"decision": "NEEDS_FIX", "findings": finding},
            {"decision": "REVIEW_PASS"},
        ])
        task.agents = {"Claude": builder, "Codex": reviewer}
        diff_re = __import__("re").compile(r"git diff (\S+) (\S+) --")

        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")     # first review -> NEEDS_FIX
        base1, before1 = diff_re.search(reviewer.prompts[-1]).groups()
        self.assertNotEqual(base1, before1)

        await task.run_once("Claude", "fixer")       # fix
        await task.run_once("Codex", "reviewer")     # re-review
        base2, before2 = diff_re.search(reviewer.prompts[-1]).groups()
        self.assertNotEqual(base2, before2, "re-review must not diff a tree against itself")
        self.assertEqual(base1, base2, "the review baseline must be held across build->fix")
        self.assertEqual(task.status, "completed")

    def test_parse_decision_rejects_missing_and_conflicting(self):
        from agents import parse_decision
        self.assertIsNone(parse_decision(""))
        self.assertIsNone(parse_decision("prose with no decision line"))
        self.assertEqual(parse_decision("AGENTIC_DECISION: REVIEW_PASS"), "REVIEW_PASS")
        self.assertEqual(parse_decision("AGENTIC_DECISION: DONE\nAGENTIC_DECISION: DONE"), "DONE")
        self.assertIsNone(parse_decision(
            "AGENTIC_DECISION: REVIEW_PASS\nAGENTIC_DECISION: NEEDS_FIX"))

    async def test_reviewer_without_clear_decision_retries_then_blocks(self):
        task, _, _ = await self.make_task()
        builder = RoleScriptAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": None}])  # never a clear decision
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")       # protocol error -> retry
        self.assertNotEqual(task.status, "completed")   # MUST NOT fail open
        self.assertEqual(task.next_role, "reviewer")
        self.assertEqual(task.protocol_retries, 1)

        await task.run_once("Codex", "reviewer")       # still unclear -> block
        self.assertEqual(task.status, "blocked")
        self.assertFalse(task.auto_mode)

    async def test_reviewer_needs_fix_without_findings_never_passes(self):
        task, _, _ = await self.make_task()
        builder = RoleScriptAgent(
            "Claude", str(self.repo),
            [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}],
        )
        reviewer = RoleScriptAgent(
            "Codex", str(self.repo),
            [{"decision": "NEEDS_FIX", "findings": []}],
        )
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertNotEqual(task.status, "completed")
        self.assertEqual(task.next_role, "reviewer")
        self.assertEqual(task.protocol_retries, 1)

        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.status, "blocked")
        self.assertFalse(task.auto_mode)

    async def test_reviewer_pass_with_findings_never_passes(self):
        task, _, _ = await self.make_task()
        finding = [{"id": "f1", "severity": "high", "file": "file.txt",
                    "note": "still broken", "status": "open"}]
        builder = RoleScriptAgent(
            "Claude", str(self.repo),
            [{"decision": "READY_FOR_REVIEW", "edit": "b\n"}],
        )
        reviewer = RoleScriptAgent(
            "Codex", str(self.repo),
            [{"decision": "REVIEW_PASS", "findings": finding}],
        )
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertNotEqual(task.status, "completed")
        self.assertEqual(task.next_role, "reviewer")
        self.assertEqual(task.protocol_retries, 1)

    async def test_completed_node_retains_resolved_findings(self):
        node = {"id": "t1", "title": "do t1", "risk": "small", "deps": [],
                "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node])
        finding = [{"id": "f1", "severity": "high", "file": "file.txt",
                    "note": "bug", "status": "open"}]
        builder = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "READY_FOR_REVIEW", "edit": "b\n"},
            {"decision": "FIXED", "edit": "f\n"},
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [
            {"decision": "NEEDS_FIX", "findings": finding},
            {"decision": "REVIEW_PASS"},
        ])
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        await task.run_once("Claude", "fixer")
        await task.run_once("Codex", "reviewer")

        n = task._node("t1")
        self.assertEqual(n["status"], "done")
        self.assertEqual(len(n["findings"]), 1)
        self.assertEqual(n["findings"][0]["status"], "fixed")   # history preserved on the node
        self.assertEqual(task.open_findings, [])                 # working set cleared
        self.assertEqual(task.status, "completed")

    # ---- DAG validation (P1.3) -------------------------------------------

    async def test_design_with_invalid_plan_block_stays_in_gate(self):
        task, _, _ = await self.make_task()
        body = "## Design\n" + ("prose. " * 60) + "\n"
        cyclic = body + "AGENTIC_TASKS:\n- a [small] deps=(b) : one\n- b [small] deps=(a) : two\n"
        task.agents["Claude"] = DesignTextAgent("Claude", str(self.repo), cyclic)
        await task.run_design("Claude")
        self.assertEqual(task.phase, "designing")           # not advanced to approval
        self.assertEqual(task.proposed_tasks, [])
        self.assertIn("invalid", task.design_feedback.lower())

        valid = body + "AGENTIC_TASKS:\n- a [small] deps=() : one\n- b [medium] deps=(a) : two\n"
        task.agents["Claude"] = DesignTextAgent("Claude", str(self.repo), valid)
        await task.run_design("Claude")
        self.assertEqual(task.phase, "awaiting_design_approval")
        self.assertEqual([t["id"] for t in task.proposed_tasks], ["a", "b"])

    async def test_approve_refuses_an_invalid_proposed_plan(self):
        task, _, _ = await self.make_task()
        await task.run_design()  # FakeAgent design, no task block -> empty plan
        task.proposed_tasks = [
            {"id": "a", "title": "a", "risk": "small", "deps": ["b"], "status": "pending", "findings": [], "fix_rounds": 0},
            {"id": "b", "title": "b", "risk": "small", "deps": ["a"], "status": "pending", "findings": [], "fix_rounds": 0},
        ]
        ok, detail = await task.approve_design()
        self.assertFalse(ok)
        self.assertIn("invalid", detail.lower())
        self.assertEqual(task.phase, "awaiting_design_approval")
        self.assertEqual(task.plan_tasks, [])   # nothing bound

    # ---- runner lifecycle (P1.4) and session generation (P2.4) -----------

    async def test_enabling_auto_during_a_manual_run_continues_automatically(self):
        task, _, _ = await self.make_task()
        gated_builder = GatedAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "impl\n"}])
        reviewer = FakeAgent("Codex", str(self.repo), "r\n", "REVIEW_PASS")
        task.agents = {"Claude": gated_builder, "Codex": reviewer}
        manager = TaskManager(str(self.tasks))
        manager.tasks[task.id] = task

        self.assertTrue(manager.start_once(task.id, agent_name="Claude", role="builder"))
        for _ in range(100):
            if task.status == "running":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(manager.runner_kinds.get(task.id), "once")

        self.assertTrue(manager.start_auto(task.id))   # enable Auto mid-run
        self.assertTrue(task.auto_mode)
        gated_builder.gate.set()                       # let the manual builder turn finish

        for _ in range(300):
            if task.status in ("completed", "blocked"):
                break
            await asyncio.sleep(0.01)
        self.assertEqual(task.status, "completed")     # auto loop continued past the one-shot
        await manager.shutdown()

    async def test_model_change_during_a_run_discards_the_stale_session(self):
        task, _, _ = await self.make_task()

        class MidChangeAgent(FakeAgent):
            async def run(self, *args, **kwargs):
                task.set_model("Claude", "brand-new-model")  # user switches model mid-turn
                return await super().run(*args, **kwargs)

        task.agents["Claude"] = MidChangeAgent("Claude", str(self.repo), "b\n", "READY_FOR_REVIEW")
        await task.run_once("Claude", "builder")
        self.assertIsNone(task.sessions["Claude"])        # stale session not written back
        self.assertEqual(task.session_turns["Claude"], 0)

    async def test_allow_build_commands_flag_reaches_the_adapter(self):
        seen = {}

        class BuildFlagAgent(FakeAgent):
            async def run(self, *args, allow_build=False, **kwargs):
                seen["allow_build"] = allow_build
                return await super().run(*args, **kwargs)

        task, _, _ = await self.make_task()
        task.agents["Claude"] = BuildFlagAgent("Claude", str(self.repo), "b\n", "READY_FOR_REVIEW")

        self.assertFalse(task.allow_build_commands)          # off by default
        await task.run_once("Claude", "builder")
        self.assertFalse(seen["allow_build"])

        task.set_build_commands(True)
        self.assertTrue(task.allow_build_commands)
        await task.run_once("Claude", "builder")
        self.assertTrue(seen["allow_build"])                 # threaded through when enabled

    async def test_stale_saved_effort_is_dropped_before_launch(self):
        seen = []

        class EffortAgent(FakeAgent):
            async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, *args, **kwargs):
                seen.append(effort)
                return await super().run(prompt, session_id, on_event, model, effort, *args, **kwargs)

        task, _, _ = await self.make_task()
        task.agents["Codex"] = EffortAgent("Codex", str(self.repo), "b\n", "READY_FOR_REVIEW")
        task.efforts["Codex"] = "ultra"   # saved before a CLI update dropped it
        resolver = AsyncMock(return_value=["low", "high"])
        with patch.object(orchestrator, "EFFORT_RESOLVER", resolver):
            await task.run_once("Codex", "builder")
        self.assertEqual(seen, [None])            # the adapter never sees the stale value
        self.assertIsNone(task.efforts["Codex"])  # and the UI now shows what actually ran

        task.efforts["Codex"] = "high"
        with patch.object(orchestrator, "EFFORT_RESOLVER", resolver):
            await task.run_once("Codex", "builder")
        self.assertEqual(seen[-1], "high")        # supported efforts pass through

        task.efforts["Codex"] = "ultra"
        with patch.object(orchestrator, "EFFORT_RESOLVER", AsyncMock(return_value=None)):
            await task.run_once("Codex", "builder")
        self.assertEqual(seen[-1], "ultra")       # unknown support never strips a choice

    async def test_fix_cap_scales_with_risk(self):
        for risk, cap in (("small", 1), ("medium", 2), ("large", 3)):
            task = await self._plan_task([{"id": "t1", "title": "t", "risk": risk,
                                           "deps": [], "status": "pending", "findings": [], "fix_rounds": 0}])
            self.assertEqual(task._fix_cap(), cap, risk)

    async def test_review_budget_blocks_node_but_continues_independent_work(self):
        node = lambda i: {"id": i, "title": f"do {i}", "risk": "small", "deps": [],
                          "status": "pending", "findings": [], "fix_rounds": 0}
        dependent = node("t3")
        dependent["deps"] = ["t1"]
        task = await self._plan_task([node("t1"), node("t2"), dependent])
        finding = [{"id": "f1", "severity": "high", "file": "file.txt", "note": "still off", "status": "open"}]
        builder = RoleScriptAgent("Claude", str(self.repo), [
            {"decision": "READY_FOR_REVIEW", "edit": "b\n"},
            {"decision": "FIXED", "edit": "f\n"},
        ])
        reviewer = RoleScriptAgent("Codex", str(self.repo), [{"decision": "NEEDS_FIX", "findings": finding}])
        task.agents = {"Claude": builder, "Codex": reviewer}

        await task.run_once("Claude", "builder")     # build t1
        await task.run_once("Codex", "reviewer")     # NEEDS_FIX -> fix (round 1, cap=1)
        self.assertEqual(task.next_role, "fixer")
        await task.run_once("Claude", "fixer")       # fix
        await task.run_once("Codex", "reviewer")     # over budget -> blocked, independent work continues
        self.assertEqual(task._node("t1")["status"], "blocked")
        self.assertTrue(task._node("t1")["findings"])          # unresolved findings kept
        self.assertEqual(task.active_task_id, "t2")            # moved on
        self.assertNotEqual(task.status, "blocked")
        await task.run_once("Claude", "builder")
        task.agents["Codex"] = RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}])
        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.status, "blocked")
        self.assertEqual(task._node("t3")["status"], "pending")
        self.assertIsNone(task.active_task_id)

    async def test_force_advance_accepts_active_node_and_moves_on(self):
        node = lambda i, deps: {"id": i, "title": f"do {i}", "risk": "medium", "deps": deps,
                                "status": "pending", "findings": [], "fix_rounds": 0}
        task = await self._plan_task([node("t1", []), node("t2", ["t1"])])
        self.assertEqual(task.active_task_id, "t1")
        ok, _ = await task.force_advance_node()
        self.assertTrue(ok)
        self.assertEqual(task._node("t1")["status"], "done")
        self.assertEqual(task.active_task_id, "t2")
        self.assertEqual(task._node("t2")["status"], "active")
        # nothing left active once the last node is accepted
        ok, _ = await task.force_advance_node()
        self.assertTrue(ok)
        self.assertEqual(task.status, "completed")
        self.assertIsNone(task.active_task_id)

    async def test_reactivate_reopens_a_finished_or_blocked_node(self):
        node = lambda i, deps, st: {"id": i, "title": f"do {i}", "risk": "small", "deps": deps,
                                    "status": st, "findings": [], "fix_rounds": 0}
        task = await self._plan_task_raw([
            node("t1", [], "done"),
            node("t2", [], "blocked"),
            node("t3", [], "active"),
        ], active="t3")

        ok, _ = await task.reactivate_node("t2")           # jump back to the blocked node
        self.assertTrue(ok)
        self.assertEqual(task.active_task_id, "t2")
        self.assertEqual(task._node("t2")["status"], "active")
        self.assertEqual(task._node("t3")["status"], "pending")   # prior active demoted
        self.assertEqual(task.next_role, "builder")
        self.assertFalse((await task.reactivate_node("t2"))[0])    # already active -> rejected

    async def _plan_task_raw(self, nodes, active):
        task, _, _ = await self.make_task()
        task.phase = "work"
        task.plan_tasks = [dict(n) for n in nodes]
        task.active_task_id = active
        task.next_role = "fixer"
        return task

    async def test_refine_resumes_the_design_session_instead_of_starting_fresh(self):
        class RecordingDesign(BaseAgent):
            def __init__(self, name, cwd):
                super().__init__(cwd, timeout_seconds=30)
                self.name = name
                self.prompts = []
                self.sessions = []
                self.calls = 0
                self.last_read_only = None

            @property
            def available(self):
                return True

            async def run(self, prompt, session_id=None, on_event=None, model=None, effort=None, on_process=None, read_only=False, allow_build=False):
                self.calls += 1
                self.prompts.append(prompt)
                self.sessions.append(session_id)
                self.last_read_only = read_only
                body = "## Design\n" + ("plan detail. " * 40) + "\nAGENTIC_TASKS:\n- a [small] deps=() : one\n"
                return AgentResult(text=body, session_id=f"dsess-{self.calls}",
                                   model="m", usage=Usage(input_tokens=5), decision=None)

        task, _, _ = await self.make_task()
        rec = RecordingDesign("Claude", str(self.repo))
        task.agents["Claude"] = rec

        await task.run_design("Claude")                       # fresh first pass
        self.assertIsNone(rec.sessions[0])                     # no session to resume yet
        self.assertEqual(task.design_session, "dsess-1")
        self.assertEqual(task.design_session_agent, "Claude")
        self.assertEqual(task.phase, "awaiting_design_approval")

        task.reject_design("Default to A4")                    # leave the approval gate
        await task.run_design("Claude", extra="Default to A4", resume=True)
        self.assertEqual(rec.sessions[1], "dsess-1")           # RESUMED the design session
        self.assertIn("Default to A4", rec.prompts[1])         # answer was sent
        self.assertNotIn("Role: DESIGN", rec.prompts[1])       # not the full fresh design prompt
        self.assertEqual(task.design_session, "dsess-2")       # session id rolls forward
        self.assertTrue(rec.last_read_only)                    # still read-only

    def test_task_dir_and_files_are_private(self):
        import stat
        task = Task("perm-demo", str(self.repo), "goal", storage_root=str(self.tasks))
        task._save()
        self.assertEqual(stat.S_IMODE(os.stat(task.workdir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(task.checkpoint_dir).st_mode), 0o700)
        for path in (task.state_path, task.context_path, task.discussion_path):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)

    async def test_first_design_failure_cannot_enter_work(self):
        task, builder, _ = await self.make_task()
        builder.run = AsyncMock(return_value=AgentResult(ok=False, error="network error", failure_kind="transient"))
        task.phase = "designing"
        await task.run_design("Claude")
        self.assertEqual(task.phase, "designing")
        self.assertTrue(task.in_design_gate)
        self.assertFalse((await task.approve_design())[0])
        self.assertFalse((await task.run_once("Codex")).ok)

    async def test_failed_refinement_cannot_approve_incomplete_prior_design(self):
        task, builder, _ = await self.make_task()
        builder.run = AsyncMock(return_value=AgentResult(ok=False, error="network error", failure_kind="transient"))
        task.design_text = "incomplete prior response"
        task.phase = "designing"
        await task.run_design("Claude")
        self.assertEqual(task.phase, "designing")
        task.phase = "awaiting_design_approval"  # approval also independently validates persisted state
        self.assertFalse((await task.approve_design())[0])
        self.assertIsNone(task.design_approved_digest)

    async def test_failed_design_preserves_a_valid_pending_design(self):
        task, builder, _ = await self.make_task()
        await task.run_design("Claude")
        original_digest = task.design_digest
        builder.run = AsyncMock(return_value=AgentResult(ok=False, error="network error", failure_kind="transient"))
        await task.run_design("Claude")
        self.assertEqual(task.phase, "awaiting_design_approval")
        self.assertTrue((await task.approve_design())[0])
        self.assertEqual(task.design_approved_digest, original_digest)

    async def test_approval_rejects_changed_design_before_build(self):
        task, _, _ = await self.make_task()
        await task.run_design("Claude")
        task.design_text += "\nUnapproved change."
        self.assertFalse((await task.approve_design())[0])
        self.assertTrue(task.in_design_gate)

    async def test_new_task_persists_gate_before_design_runner_starts(self):
        manager = TaskManager(str(self.tasks))
        manager.start_design = lambda *args, **kwargs: True
        task = await manager.create(str(self.repo), "new goal")
        loaded = TaskManager(str(self.tasks)).get(task.id)
        self.assertTrue(loaded.in_design_gate)
        self.assertFalse(manager.start_auto(task.id))

    async def test_review_budget_never_completes_unresolved_nodes_at_any_risk(self):
        for risk, cap in (("small", 1), ("medium", 2), ("large", 3)):
            with self.subTest(risk=risk):
                task = await self._plan_task([{"id": "t1", "title": "one", "risk": risk,
                                               "deps": [], "status": "pending"}])
                task.agents["Codex"] = RoleScriptAgent("Codex", str(self.repo), [{
                    "decision": "NEEDS_FIX", "findings": [{"id": "f1", "severity": "critical",
                    "file": "file.txt", "note": "broken", "status": "open"}]}])
                task.agents["Claude"] = RoleScriptAgent("Claude", str(self.repo), [
                    {"decision": "FIXED", "edit": "attempt\n"}])
                for _ in range(cap):
                    await task.run_once("Codex", "reviewer")
                    await task.run_once("Claude", "fixer")
                await task.run_once("Codex", "reviewer")
                self.assertEqual(task._node("t1")["status"], "blocked")
                self.assertEqual(task.status, "blocked")
                self.assertEqual(task._node("t1")["findings"][0]["severity"], "critical")

    async def test_failed_recovery_keeps_marker_in_memory_and_on_disk(self):
        task, _, _ = await self.make_task()
        base = await task._snapshot_tree()
        task.active_before_tree = base
        task._save()
        with patch.object(task, "_snapshot_tree", AsyncMock(side_effect=RuntimeError("disk unavailable"))):
            with self.assertRaisesRegex(RuntimeError, "disk unavailable"):
                await task.recover_interrupted_edits()
        self.assertEqual(task.active_before_tree, base)
        self.assertEqual(json.loads(Path(task.state_path).read_text())["active_before_tree"], base)

    async def test_checkpoint_failure_keeps_recovery_marker(self):
        task, _, _ = await self.make_task()
        base = await task._snapshot_tree()
        task.active_before_tree = base
        (self.repo / "file.txt").write_text("interrupted edit\n")
        with patch.object(task, "_record_checkpoint", AsyncMock(side_effect=RuntimeError("patch unavailable"))):
            with self.assertRaisesRegex(RuntimeError, "patch unavailable"):
                await task.recover_interrupted_edits()
        self.assertEqual(task.active_before_tree, base)

    async def test_recovery_save_failure_restores_marker(self):
        task, _, _ = await self.make_task()
        base = await task._snapshot_tree()
        task.active_before_tree = base
        with patch.object(task, "_save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                await task._recover_active_before_tree()
        self.assertEqual(task.active_before_tree, base)

    async def test_recovery_reuses_checkpoint_saved_before_marker_clear(self):
        task, _, _ = await self.make_task()
        base = await task._snapshot_tree()
        task.active_before_tree = base
        (self.repo / "file.txt").write_text("interrupted edit\n")
        await task.recover_interrupted_edits()
        count = len(task.checkpoints)
        task.active_before_tree = base  # simulate crash after checkpoint saved but before clearing marker
        await task.recover_interrupted_edits()
        self.assertEqual(len(task.checkpoints), count)
        self.assertIsNone(task.active_before_tree)

    async def test_startup_recovery_failure_blocks_auto_and_preserves_marker(self):
        task, _, _ = await self.make_task()
        task.active_before_tree = await task._snapshot_tree()
        task.auto_mode = True
        task._save()
        manager = TaskManager(str(self.tasks))
        loaded = manager.get(task.id)
        with patch.object(loaded, "_snapshot_tree", AsyncMock(side_effect=RuntimeError("snapshot failed"))), \
             patch.object(manager, "start_auto") as start:
            await manager.resume_pending()
        start.assert_not_called()
        self.assertEqual(loaded.status, "blocked")
        self.assertFalse(loaded.auto_mode)
        self.assertIsNotNone(loaded.active_before_tree)
        self.assertIn("snapshot failed", loaded.messages[-1].text)
        loaded.agents = {name: FakeAgent(name, str(self.repo)) for name in ("Claude", "Codex")}
        result = await loaded.run_once("Claude")
        self.assertTrue(result.ok)  # recovery may be retried after the failure is resolved

    async def test_recovered_checkpoint_keeps_turn_identity_and_progress(self):
        task, _, _ = await self.make_task()
        task.active_before_tree = await task._snapshot_tree()
        task.active_before_state = task._execution_state()
        task.active_turn = {"agent": "Codex", "role": "fixer"}
        (self.repo / "file.txt").write_text("interrupted fix\n")
        await task.recover_interrupted_edits()
        checkpoint = task.checkpoints[-1]
        self.assertEqual((checkpoint["agent"], checkpoint["role"]), ("Codex", "fixer"))
        self.assertIsNotNone(checkpoint["before_state"])
        self.assertIsNone(task.active_before_state)

    async def test_revert_completed_node_restores_dag_before_its_change(self):
        node = lambda i, deps: {"id": i, "title": i, "risk": "medium", "deps": deps, "status": "pending"}
        task = await self._plan_task([node("t1", []), node("t2", ["t1"])])
        task.agents = {
            "Claude": RoleScriptAgent("Claude", str(self.repo), [{"decision": "READY_FOR_REVIEW", "edit": "build\n"}]),
            "Codex": RoleScriptAgent("Codex", str(self.repo), [{"decision": "REVIEW_PASS"}]),
        }
        original = (self.repo / "file.txt").read_text()
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        self.assertEqual(task.active_task_id, "t2")
        self.assertTrue((await task.revert_last())[0])
        self.assertEqual((self.repo / "file.txt").read_text(), original)
        self.assertEqual(task.active_task_id, "t1")
        self.assertEqual(task._node("t1")["status"], "active")
        self.assertEqual(task._node("t2")["status"], "pending")
        self.assertEqual(task.next_role, "builder")
        self.assertFalse(task.auto_mode)

    async def test_revert_fixer_restores_findings_and_accumulated_review_base(self):
        task, _, _ = await self.make_task()
        findings = [{"id": "f1", "severity": "high", "file": "file.txt", "note": "bad", "status": "open"}]
        task.agents = {
            "Claude": RoleScriptAgent("Claude", str(self.repo), [
                {"decision": "READY_FOR_REVIEW", "edit": "build\n"},
                {"decision": "FIXED", "edit": "fix\n"}]),
            "Codex": RoleScriptAgent("Codex", str(self.repo), [{"decision": "NEEDS_FIX", "findings": findings}]),
        }
        base = task.review_base_tree
        await task.run_once("Claude", "builder")
        await task.run_once("Codex", "reviewer")
        await task.run_once("Claude", "fixer")
        self.assertEqual(task.open_findings[0]["status"], "fixed")
        self.assertTrue((await task.revert_last())[0])
        self.assertEqual(task.open_findings[0]["status"], "open")
        self.assertEqual(task.next_role, "fixer")
        self.assertEqual(task.fix_rounds, 1)
        self.assertEqual(task.review_base_tree, base)
        self.assertIn("build", (self.repo / "file.txt").read_text())
        self.assertNotIn("fix", (self.repo / "file.txt").read_text())

    async def test_legacy_dag_checkpoint_refuses_unsafe_revert(self):
        task = await self._plan_task([{"id": "t1", "title": "one", "risk": "small", "deps": [], "status": "pending"}])
        await task.run_once("Claude", "builder")
        task.checkpoints[-1].pop("before_state")
        current = (self.repo / "file.txt").read_text()
        self.assertFalse((await task.revert_last())[0])
        self.assertEqual((self.repo / "file.txt").read_text(), current)

    async def test_repository_lock_survives_hard_server_kill_while_agent_lives(self):
        marker = self.root / "agent.pid"
        worker_script = '''
import asyncio, sys
from orchestrator import Task
from agents import BaseAgent
async def main():
    task = Task("owner", sys.argv[1], "goal", storage_root=sys.argv[2])
    await task.initialize_repo()
    async with task._repo_guard():
        agent = BaseAgent(sys.argv[1], timeout_seconds=30)
        agent._repo_lock_fd = task.agents["Claude"]._repo_lock_fd
        child = "import os, pathlib, sys, time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
        await agent._run_jsonl([sys.executable, "-c", child, sys.argv[3]], "", lambda _: None, None, None)
asyncio.run(main())
'''
        worker = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", worker_script, str(self.repo), str(self.root / "worker-tasks"), str(marker),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        child_pid = None
        waiter = None
        try:
            async def wait_marker():
                while not marker.exists():
                    if worker.returncode is not None:
                        self.fail("lock owner exited before starting its agent")
                    await asyncio.sleep(0.02)
            await asyncio.wait_for(wait_marker(), 5)
            child_pid = int(marker.read_text())
            worker.kill()
            await worker.wait()
            task, _, _ = await self.make_task()
            entered = asyncio.Event()
            async def acquire():
                async with task._repo_guard():
                    entered.set()
            waiter = asyncio.create_task(acquire())
            await asyncio.sleep(0.3)
            self.assertFalse(entered.is_set(), "restart must wait for the old agent")
            os.killpg(child_pid, signal.SIGTERM)
            await asyncio.wait_for(waiter, 5)
            self.assertTrue(entered.is_set())
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()
            if child_pid:
                try:
                    os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if waiter and not waiter.done():
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
