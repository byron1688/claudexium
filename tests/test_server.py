import unittest

from starlette.requests import Request

import server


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


if __name__ == "__main__":
    unittest.main()
