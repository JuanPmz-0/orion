"""Testes ponta a ponta do servidor REST com engine falsa."""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import unittest

from api.net_guard import RateLimiter, pick_cors_origin
from api.rest.server import OrionRestServer
from config.settings import OrionSettings


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Engine:
    pass


class RateLimiterTests(unittest.TestCase):
    def test_blocks_after_limit_and_recovers(self) -> None:
        rl = RateLimiter(2, window_seconds=10)
        self.assertTrue(rl.hit("a", now=0))
        self.assertTrue(rl.hit("a", now=1))
        self.assertFalse(rl.hit("a", now=2))
        self.assertTrue(rl.hit("b", now=2))
        self.assertTrue(rl.hit("a", now=12))

    def test_cors_origin_selection(self) -> None:
        self.assertIsNone(pick_cors_origin("http://evil.com", []))
        self.assertIsNone(pick_cors_origin("http://evil.com", ["http://ok.com"]))
        self.assertEqual(pick_cors_origin("http://ok.com", ["http://ok.com"]), "http://ok.com")
        self.assertEqual(pick_cors_origin("http://x.com", ["*"]), "*")
        self.assertIsNone(pick_cors_origin(None, ["*"]))


class RestServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.port = _free_port()
        self.server = OrionRestServer(
            _Engine(),
            OrionSettings(),
            host="127.0.0.1",
            port=self.port,
            token="s3gredo",
            max_body_bytes=100,
            rate_limit_per_minute=1000,
            auth_failures_per_minute=3,
            cors_origins=["http://app.local"],
        )
        await self.server.start()

    async def asyncTearDown(self) -> None:
        self.server.stop()

    def _req(self, method, path, headers=None, body=None):
        def go():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.request(method, path, body=body, headers=headers or {})
            r = c.getresponse()
            data = r.read()
            hdrs = dict(r.getheaders())
            c.close()
            return r.status, hdrs, data

        return asyncio.to_thread(go)

    async def test_requires_token(self) -> None:
        status, _, _ = await self._req("GET", "/ping")
        self.assertEqual(status, 401)
        status, _, data = await self._req("GET", "/ping", {"X-Orion-Token": "s3gredo"})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["pong"])

    async def test_cors_only_for_allowed_origin(self) -> None:
        h = {"X-Orion-Token": "s3gredo"}
        _, hdrs, _ = await self._req("GET", "/ping", {**h, "Origin": "http://evil.com"})
        self.assertNotIn("Access-Control-Allow-Origin", hdrs)
        _, hdrs, _ = await self._req("GET", "/ping", {**h, "Origin": "http://app.local"})
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "http://app.local")

    async def test_oversized_body_is_rejected(self) -> None:
        status, _, _ = await self._req(
            "POST",
            "/query",
            {"X-Orion-Token": "s3gredo", "Content-Type": "application/json"},
            body=json.dumps({"q": "x" * 500}),
        )
        self.assertEqual(status, 413)

    async def test_bad_query_param_does_not_crash(self) -> None:
        status, _, _ = await self._req("GET", "/audit?n=abc", {"X-Orion-Token": "s3gredo"})
        self.assertNotEqual(status, 500)

    async def test_brute_force_is_locked_out(self) -> None:
        for _ in range(3):
            status, _, _ = await self._req("GET", "/ping", {"X-Orion-Token": "errado"})
            self.assertEqual(status, 401)
        status, _, _ = await self._req("GET", "/ping", {"X-Orion-Token": "s3gredo"})
        self.assertEqual(status, 429)


if __name__ == "__main__":
    unittest.main()
