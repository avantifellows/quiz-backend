import asyncio
import unittest

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from main import MAX_REQUESTS_AT_ONCE, app as quiz_app, wait_for_a_turn


class TestRequestsAtOnce(unittest.IsolatedAsyncioTestCase):
    async def test_extra_requests_wait_their_turn_and_errors_give_it_back(self):
        app = FastAPI()
        app.state.turns = asyncio.Semaphore(MAX_REQUESTS_AT_ONCE)
        running, most = 0, 0

        @app.get("/{number}", dependencies=[Depends(wait_for_a_turn)])
        async def endpoint(number: int):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
            if number % 2:
                raise RuntimeError("a failed request")

        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            replies = await asyncio.wait_for(
                asyncio.gather(*(client.get(f"/{n}") for n in range(50))), timeout=5
            )

        self.assertEqual(most, MAX_REQUESTS_AT_ONCE)
        self.assertEqual(sum(r.status_code == 200 for r in replies), 25)

    def test_every_endpoint_except_health_waits_its_turn(self):
        without = [
            route.path
            for route in quiz_app.routes
            if hasattr(route, "dependant")
            and wait_for_a_turn not in [d.call for d in route.dependant.dependencies]
        ]
        self.assertEqual(without, ["/health"])
