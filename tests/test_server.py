import json
import unittest
import tempfile
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from starlette.requests import Request

import orchestrator
import server
from orchestrator import Task

# server wires the live catalog into the orchestrator at import; keep other test
# modules from spawning the real CLIs through it.
orchestrator.EFFORT_RESOLVER = None


def _make_request(method, host_header, origin=None, path="/api/tasks", client_host="127.0.0.1"):
    headers = [(b"host", host_header.encode())]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": headers,
        "scheme": "http",
        "server": ("127.0.0.1", 8777),
        "client": (client_host, 1234),
    }
    return Request(scope)


class SecurityMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    def test_loopback_predicate(self):
        for good in ("127.0.0.1", "localhost", "::1", "127.5.9.9"):
            self.assertTrue(server._is_loopback_host(good), good)
        for bad in ("evil.example.com", "10.0.0.4", "192.168.1.5", "0.0.0.0", None):
            self.assertFalse(server._is_loopback_host(bad), bad)

    async def test_non_loopback_host_is_rejected(self):
        async def call_next(_req):
            raise AssertionError("request must not reach the app")
        resp = await server.guard_local_only(_make_request("GET", "evil.example.com"), call_next)
        self.assertEqual(resp.status_code, 421)

    async def test_remote_client_cannot_spoof_a_loopback_host(self):
        async def call_next(_req):
            raise AssertionError("request must not reach the app")
        req = _make_request("POST", "127.0.0.1:8777", client_host="192.168.1.50",
                            path="/api/tasks/x/action")
        resp = await server.guard_local_only(req, call_next)
        self.assertEqual(resp.status_code, 403)

    async def test_cross_origin_state_change_is_rejected(self):
        async def call_next(_req):
            raise AssertionError("request must not reach the app")
        req = _make_request("POST", "127.0.0.1:8777", origin="http://evil.example.com",
                            path="/api/tasks/x/action")
        resp = await server.guard_local_only(req, call_next)
        self.assertEqual(resp.status_code, 403)

    async def test_same_origin_state_change_is_allowed(self):
        sentinel = object()

        async def call_next(_req):
            return sentinel
        req = _make_request("POST", "127.0.0.1:8777", origin="http://127.0.0.1:8777",
                            path="/api/tasks/x/action")
        self.assertIs(await server.guard_local_only(req, call_next), sentinel)

    async def test_loopback_get_is_allowed(self):
        sentinel = object()

        async def call_next(_req):
            return sentinel
        resp = await server.guard_local_only(_make_request("GET", "localhost:8777"), call_next)
        self.assertIs(resp, sentinel)


class ModelActionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.task = Task("model-test", self.temp.name, "test", storage_root=self.temp.name)
        self.task.models["Codex"] = "old"
        self.task.efforts["Codex"] = "max"
        self.task.efforts["Claude"] = "high"
        self.catalog = {"Codex": {"model_efforts": {"new": ["low"], "old": ["low", "max"],
                                                   "no-effort": []}, "default_model": "new"}}
        get = patch.object(server.manager, "get", return_value=self.task)
        get.start()
        self.addCleanup(get.stop)
        catalog = patch.object(server.model_catalog, "get_catalog", new=AsyncMock(return_value=self.catalog))
        catalog.start()
        self.addCleanup(catalog.stop)

    async def test_model_switch_resets_incompatible_effort_and_persists(self):
        queue = self.task.subscribe()
        result = await server.action("model-test", server.Action(type="model", target="Codex", text="new"))
        self.assertIsNone(result["efforts"]["Codex"])
        self.assertEqual(self.task.efforts["Claude"], "high")
        with open(self.task.state_path, encoding="utf-8") as handle:
            self.assertIsNone(json.load(handle)["efforts"]["Codex"])
        events = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertEqual(events[-1]["type"], "state")
        self.assertIsNone(events[-1]["state"]["efforts"]["Codex"])

    async def test_option_like_model_and_effort_values_are_rejected(self):
        for kind, value in (("model", "--dangerously-skip-permissions"), ("model", "a b"),
                            ("effort", "-x"), ("effort", 'high"')):
            with self.assertRaises(HTTPException) as caught:
                await server.action("model-test", server.Action(type=kind, target="Codex", text=value))
            self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual((self.task.models["Codex"], self.task.efforts["Codex"]), ("old", "max"))
        await server.action("model-test", server.Action(type="model", target="Claude", text="claude-fable-5-1[1m]"))
        self.assertEqual(self.task.models["Claude"], "claude-fable-5-1[1m]")

    async def test_bare_run_on_finished_task_is_refused_with_a_reason(self):
        self.task.status = "completed"
        with self.assertRaises(HTTPException) as caught:
            await server.action("model-test", server.Action(type="run", target="Claude", role="reviewer"))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("@Claude <request>", caught.exception.detail)
        self.assertEqual(self.task.status, "completed")

    async def test_model_switch_keeps_compatible_effort(self):
        self.task.efforts["Codex"] = "low"
        await server.action("model-test", server.Action(type="model", target="Codex", text="new"))
        self.assertEqual(self.task.efforts["Codex"], "low")

    async def test_default_unknown_and_no_effort_models_reset_old_effort(self):
        for model in (None, "custom", "no-effort"):
            with self.subTest(model=model):
                self.task.models["Codex"] = "old"
                self.task.efforts["Codex"] = "max"
                await server.action("model-test", server.Action(type="model", target="Codex", text=model))
                self.assertIsNone(self.task.efforts["Codex"])

    async def test_effort_api_rejects_unsupported_value_but_accepts_default(self):
        self.task.models["Codex"] = "new"
        self.task.efforts["Codex"] = "low"
        with self.assertRaises(HTTPException) as caught:
            await server.action("model-test", server.Action(type="effort", target="Codex", text="max"))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(self.task.efforts["Codex"], "low")
        await server.action("model-test", server.Action(type="effort", target="Codex", text=""))
        self.assertIsNone(self.task.efforts["Codex"])


if __name__ == "__main__":
    unittest.main()
