import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import model_catalog

from model_catalog import codex_entry_from_model_list, parse_claude_help, supported_efforts

CLAUDE_HELP = """
  --effort <level>                      Effort level for the current session
                                        (low, medium, high, xhigh, max)
  --model <model>                       Model for the current session. Provide
                                        an alias for the latest model (e.g.
                                        'fable', 'opus', or 'sonnet') or a
                                        model's full name (e.g.
                                        'claude-fable-5').
  -n, --name <name>                     Set a display name for this session
                                        ('ignored', not a model)
"""


class ModelCatalogTests(unittest.TestCase):
    def test_claude_help_yields_aliases_full_names_and_efforts(self):
        models, efforts = parse_claude_help(CLAUDE_HELP)
        self.assertEqual(models, ["fable", "opus", "sonnet", "claude-fable-5"])
        self.assertEqual(efforts, ["low", "medium", "high", "xhigh", "max"])

    def test_claude_help_without_model_section_yields_nothing(self):
        self.assertEqual(parse_claude_help("Usage: claude [options]"), ([], []))

    def test_codex_model_list_keeps_visible_models_and_per_model_efforts(self):
        entry = codex_entry_from_model_list([
            {"id": "a", "model": "gpt-a", "displayName": "GPT-A", "hidden": False, "isDefault": True,
             "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "ultra"}]},
            {"id": "b", "model": "gpt-b", "displayName": "GPT-B", "hidden": False, "isDefault": False,
             "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "max"}]},
            {"id": "h", "model": "internal", "hidden": True, "supportedReasoningEfforts": []},
        ])
        self.assertEqual([m["value"] for m in entry["model_suggestions"]], ["gpt-a", "gpt-b"])
        self.assertEqual(entry["default_model"], "gpt-a")
        self.assertEqual(entry["model_efforts"]["gpt-b"], ["low", "max"])
        self.assertEqual(entry["efforts"], ["low", "ultra", "max"])
        self.assertIsNone(entry["error"])

    def test_empty_codex_list_reports_an_error(self):
        self.assertTrue(codex_entry_from_model_list([])["error"])

    def test_efforts_use_selected_model_or_default_without_union_fallback(self):
        entry = {"model_efforts": {"a": ["low"], "b": []},
                 "default_model": "a", "efforts": ["low", "max"]}
        self.assertEqual(supported_efforts(entry, None), ["low"])
        self.assertEqual(supported_efforts(entry, "b"), [])
        self.assertIsNone(supported_efforts(entry, "custom"))

    def test_provider_wide_efforts_and_discovery_failure(self):
        self.assertEqual(supported_efforts({"efforts": ["high"]}, "opus"), ["high"])
        self.assertIsNone(supported_efforts({"error": "offline", "efforts": ["high"]}, "opus"))
        self.assertIsNone(supported_efforts({}, None))


class _FakeCodexServer:
    """Stands in for `codex app-server`: a real StreamReader fed one huge reply line."""

    def __init__(self, reply: bytes, limit: int):
        self.returncode = None
        self.stdout = asyncio.StreamReader(limit=limit)
        self.stdout.feed_data(reply)
        self.stdout.feed_eof()
        self.stdin = self

    def write(self, _data):
        pass

    async def drain(self):
        pass

    def kill(self):
        self.returncode = -9

    async def wait(self):
        return self.returncode


def _model_list_reply(count: int) -> bytes:
    models = [{"model": f"gpt-{i}", "displayName": f"GPT {i} " + "x" * 600, "hidden": False,
               "isDefault": i == 0, "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
              for i in range(count)]
    return (json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"data": models}}) + "\n").encode()


class CodexDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_model_list_reply_is_parsed(self):
        reply = _model_list_reply(120)
        self.assertGreater(len(reply), 64 * 1024)   # beyond asyncio's default line limit

        async def spawn(*_args, limit=2 ** 16, **_kwargs):
            return _FakeCodexServer(reply, limit)

        with patch.object(asyncio, "create_subprocess_exec", new=spawn):
            entry = await model_catalog._codex_catalog()
        self.assertIsNone(entry["error"])
        self.assertEqual(len(entry["model_suggestions"]), 120)

    async def test_oversized_reply_is_a_discovery_error_not_a_crash(self):
        async def spawn(*_args, **_kwargs):
            return _FakeCodexServer(_model_list_reply(120), 1024)

        with patch.object(asyncio, "create_subprocess_exec", new=spawn):
            entry = await model_catalog._codex_catalog()
        self.assertTrue(entry["error"])

    async def test_one_provider_crashing_keeps_the_other_and_the_catalog(self):
        claude = model_catalog._entry([{"label": "opus", "value": "opus"}], source="claude --help")
        with patch.object(model_catalog, "_claude_catalog", new=AsyncMock(return_value=claude)), \
                patch.object(model_catalog, "_codex_catalog", new=AsyncMock(side_effect=KeyError("boom"))):
            catalog = await model_catalog.get_catalog(force=True)
        model_catalog._cache = None
        self.assertEqual(catalog["Claude"], claude)
        self.assertIn("boom", catalog["Codex"]["error"])

    async def test_stale_cache_is_served_while_refreshing_in_background(self):
        old = {"Claude": model_catalog._entry(source="old"), "Codex": model_catalog._entry(source="old")}
        new = model_catalog._entry([{"label": "opus", "value": "opus"}], source="new")
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_probe():
            started.set()
            await release.wait()
            return new

        self.addCleanup(setattr, model_catalog, "_cache", None)
        model_catalog._cache = old
        model_catalog._cache_at = model_catalog.time.monotonic() - model_catalog.CACHE_TTL_SECONDS - 1
        with patch.object(model_catalog, "_claude_catalog", new=slow_probe), \
                patch.object(model_catalog, "_codex_catalog", new=AsyncMock(return_value=new)):
            self.assertIs(await model_catalog.get_catalog(), old)   # no wait on the CLIs
            await started.wait()
            self.assertIs(await model_catalog.get_catalog(), old)   # still no second probe
            release.set()
            await model_catalog._refresh_task
            self.assertEqual((await model_catalog.get_catalog())["Claude"], new)

    async def test_failed_discovery_is_retried_sooner_than_a_good_one(self):
        self.addCleanup(setattr, model_catalog, "_cache", None)
        model_catalog._cache = {"Claude": model_catalog._entry(source="x"),
                                "Codex": model_catalog._entry(source="x", error="boom")}
        model_catalog._cache_at = model_catalog.time.monotonic() - model_catalog.ERROR_TTL_SECONDS - 1
        self.assertFalse(model_catalog._is_fresh())
        model_catalog._cache["Codex"]["error"] = None
        self.assertTrue(model_catalog._is_fresh())


if __name__ == "__main__":
    unittest.main()
