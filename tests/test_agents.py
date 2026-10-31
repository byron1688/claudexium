import os
import sys
import time
import unittest

from agents import AgentResult, BaseAgent, CodexAgent, Usage, classify_error, parse_decision


class CaptureCodex(CodexAgent):
    def __init__(self):
        super().__init__(".")
        self.command = None
        self.stdin_text = None

    @property
    def available(self):
        return True

    async def _run_jsonl(self, cmd, stdin_text, handle_stdout, on_event, on_process):
        self.command = cmd
        self.stdin_text = stdin_text
        handle_stdout('{"type":"thread.started","thread_id":"session-2"}')
        handle_stdout('{"type":"item.completed","item":{"type":"agent_message","text":"ok\\nAGENTIC_DECISION: DONE"}}')
        handle_stdout('{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":80,"output_tokens":9,"reasoning_output_tokens":3}}')
        return 0, "", 123, False


class AgentAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_decision_parser(self):
        self.assertEqual(parse_decision("x\nAGENTIC_DECISION: DONE\n"), "DONE")
        self.assertIsNone(parse_decision("looks done"))

    def test_rate_limit_retry_parsing(self):
        kind, retry_at = classify_error("Usage limit reached; try again in 2 minutes", now=1000)
        self.assertEqual(kind, "rate_limit")
        self.assertEqual(retry_at, 1120)

    def test_error_kinds(self):
        self.assertEqual(classify_error("authentication required")[0], "auth")
        self.assertEqual(classify_error("service temporarily unavailable")[0], "transient")
        self.assertEqual(classify_error("bad model name")[0], "fatal")

    async def test_codex_resume_options_precede_subcommand_and_prompt_uses_stdin(self):
        agent = CaptureCodex()
        result = await agent.run(
            "secret prompt",
            session_id="session-1",
            model="gpt-test",
            effort="high",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.session_id, "session-2")
        self.assertEqual(result.decision, "DONE")
        self.assertEqual(agent.stdin_text, "secret prompt")
        self.assertNotIn("secret prompt", agent.command)
        self.assertLess(agent.command.index("--sandbox"), agent.command.index("resume"))
        self.assertEqual(agent.command[-3:], ["resume", "session-1", "-"])
        self.assertEqual(result.usage.input_tokens, 100)
        self.assertEqual(result.usage.cached_input_tokens, 80)

    def test_usage_cached_tokens_are_a_breakdown(self):
        usage = Usage(input_tokens=100, cached_input_tokens=80, output_tokens=10)
        self.assertEqual(usage.input_tokens + usage.output_tokens, 110)

    async def test_early_exit_surfaces_stderr_instead_of_broken_pipe(self):
        # A CLI that exits before reading stdin (bad flag, auth, unknown model) used
        # to raise BrokenPipeError and lose the real error. The prompt is larger than
        # the pipe buffer so the write genuinely breaks.
        agent = BaseAgent(".", timeout_seconds=10)
        lines = []
        code, stderr, _pid, timed_out = await agent._run_jsonl(
            ["/bin/sh", "-c", "echo real-error-on-stderr >&2; exit 3"],
            "x" * (1024 * 1024),
            lambda line: lines.append(line),
            None, None,
        )
        self.assertFalse(timed_out)
        self.assertEqual(code, 3)
        self.assertIn("real-error-on-stderr", stderr)

    async def test_stream_handler_failure_terminates_agent_before_returning(self):
        agent = BaseAgent(".", timeout_seconds=10)
        pids = []
        def broken_handler(_line):
            raise ValueError("malformed event")
        with self.assertRaisesRegex(ValueError, "malformed event"):
            await agent._run_jsonl(
                [sys.executable, "-c", "import time; print('event', flush=True); time.sleep(30)"],
                "", broken_handler, None, lambda pid: pids.append(pid) if pid else None)
        self.assertEqual(len(pids), 1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pids[0], 0)
        self.assertIsNone(agent._proc)


if __name__ == "__main__":
    unittest.main()
