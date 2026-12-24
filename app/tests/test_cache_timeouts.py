"""Redis failure deadlines without touching shared Redis or MongoDB."""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

import cache
from settings import CacheSettings


class CacheTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = CacheSettings(cache_enabled=True, redis_timeout_seconds=0.05)
        self.config = patch.object(cache, "_cache_settings", return_value=self.settings)
        self.config.start()
        cache.redis_client = None
        cache._last_connect_attempt_ts = 0
        cache._failing_since = None

    async def asyncTearDown(self):
        await cache.close_cache()
        self.config.stop()

    async def stall(self, *args):
        await asyncio.sleep(10)

    async def test_startup_with_silent_tcp_server_returns_promptly(self):
        writers = []

        async def silent(reader, writer):
            writers.append(writer)
            try:
                await reader.read()
            finally:
                writer.close()

        server = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        self.settings.redis_url = f"redis://127.0.0.1:{port}/0"
        try:
            started = time.monotonic()
            await asyncio.wait_for(cache.init_cache(), timeout=1)
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertIsNone(cache.redis_client)
        finally:
            server.close()
            for writer in writers:
                writer.close()
                await writer.wait_closed()
            await server.wait_closed()

    async def test_get_timeout_falls_back_without_immediate_reconnect(self):
        client = AsyncMock()
        client.get.side_effect = self.stall
        cache.redis_client = client
        cache._failing_since = time.monotonic() - 2
        with patch.object(cache.redis.Redis, "from_pool") as connect:
            self.assertIsNone(await asyncio.wait_for(cache.cache_get("test"), 1))
            self.assertIsNone(await cache.cache_get("test"))
            await cache.cache_set("test", {"value": 1})
            connect.assert_not_called()
        client.aclose.assert_awaited_once()

    async def test_set_timeout_is_bounded(self):
        client = AsyncMock()
        client.setex.side_effect = self.stall
        cache.redis_client = client
        cache._failing_since = time.monotonic() - 2
        await asyncio.wait_for(cache.cache_set("test", {"value": 1}), 1)
        self.assertIsNone(cache.redis_client)
        client.aclose.assert_awaited_once()

    async def test_failed_ping_closes_candidate(self):
        candidate = AsyncMock()
        candidate.ping.side_effect = self.stall
        with patch.object(cache.redis.Redis, "from_pool", return_value=candidate):
            await asyncio.wait_for(cache.init_cache(), 1)
        candidate.aclose.assert_awaited_once()
        self.assertIsNone(cache.redis_client)

    async def test_client_recovers_after_backoff(self):
        candidate = AsyncMock()
        candidate.get.return_value = '{"value": 1}'
        cache._last_connect_attempt_ts = time.monotonic() - 6
        with patch.object(cache.redis.Redis, "from_pool", return_value=candidate):
            self.assertEqual(await cache.cache_get("test"), {"value": 1})
        self.assertIs(cache.redis_client, candidate)

    async def test_slow_cleanup_is_bounded(self):
        client = AsyncMock()
        client.aclose.side_effect = self.stall
        cache.redis_client = client
        await asyncio.wait_for(cache.close_cache(), 1)
        self.assertIsNone(cache.redis_client)

    async def test_old_failure_does_not_disconnect_replacement(self):
        old, new = AsyncMock(), AsyncMock()
        cache.redis_client = new
        await cache._discard_failed_client(old)
        self.assertIs(cache.redis_client, new)
        new.aclose.assert_not_awaited()

    async def test_one_failure_keeps_the_client(self):
        client = AsyncMock()
        client.get.side_effect = [None, ConnectionError("busy"), '{"value": 1}']
        cache.redis_client = client
        for expected in [None, None, {"value": 1}]:
            self.assertEqual(await cache.cache_get("test"), expected)
        client.aclose.assert_not_awaited()

    async def test_client_is_dropped_only_after_a_run_of_failures(self):
        client = AsyncMock()
        client.get.side_effect = ConnectionError("down")
        cache.redis_client = client
        await cache.cache_get("test")
        self.assertIs(cache.redis_client, client)
        cache._failing_since -= cache._REDIS_DOWN_AFTER_SECONDS
        await cache.cache_get("test")
        self.assertIsNone(cache.redis_client)

    async def test_burst_above_pool_size_is_served_from_cache(self):
        """More simultaneous reads than connections must wait, not fail and drop the cache."""

        async def redis_stub(reader, writer):
            try:
                while line := await reader.readline():
                    parts = []
                    for _ in range(int(line[1:])):
                        size = int((await reader.readline())[1:])
                        parts.append((await reader.readexactly(size + 2))[:-2])
                    is_get = parts[0].upper() == b"GET"
                    writer.write(b"$1\r\n7\r\n" if is_get else b"+PONG\r\n")
                    await writer.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(redis_stub, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        self.settings.redis_url = f"redis://127.0.0.1:{port}/0"
        self.settings.redis_max_connections = 3
        self.settings.redis_timeout_seconds = 2
        try:
            await cache.init_cache()
            reads = await asyncio.gather(*(cache.cache_get("test") for _ in range(60)))
            self.assertEqual(reads, [7] * 60)
            self.assertIsNotNone(cache.redis_client)
        finally:
            await cache.close_cache()
            server.close()
            await server.wait_closed()

    def test_invalid_deadlines_rejected(self):
        for value in [0, -1, 6]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                CacheSettings(redis_timeout_seconds=value)
