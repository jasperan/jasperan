"""github_stats: the async contract and rate-limit handling (fully offline)."""

import ast
import asyncio
import contextlib
import inspect
import io
import time
import unittest
from pathlib import Path
from unittest import mock

import github_stats
from github_stats import Queries, Stats

ROOT = Path(__file__).resolve().parent.parent
STAT_PROPERTIES = {
    "name",
    "stargazers",
    "forks",
    "languages",
    "languages_proportional",
    "repos",
    "total_contributions",
    "lines_changed",
    "views",
}


class AsyncContractTests(unittest.TestCase):
    def test_every_stats_property_is_awaitable(self):
        properties = dict(inspect.getmembers(Stats, lambda member: isinstance(member, property)))
        self.assertTrue(STAT_PROPERTIES <= set(properties), set(properties))
        for name, prop in properties.items():
            self.assertTrue(inspect.iscoroutinefunction(prop.fget), f"Stats.{name} must be `async def`")

    def test_api_calls_are_coroutines(self):
        for name in ("query", "query_rest", "check_rate_limit"):
            self.assertTrue(inspect.iscoroutinefunction(getattr(Queries, name)), name)

    def test_async_modules_never_sleep_synchronously(self):
        for module in ("github_stats.py", "generate_images.py"):
            for node in ast.walk(ast.parse((ROOT / module).read_text())):
                if isinstance(node, ast.Call):
                    func = node.func
                    blocking = isinstance(func, ast.Attribute) and func.attr == "sleep"
                    blocking = blocking and isinstance(func.value, ast.Name) and func.value.id == "time"
                    self.assertFalse(blocking, f"{module}:{node.lineno} calls time.sleep")


@contextlib.contextmanager
def stubbed_sleep():
    """asyncio.sleep is recorded instead of awaited; a blocking time.sleep fails the test at once."""
    with (
        mock.patch.object(github_stats.asyncio, "sleep", mock.AsyncMock()) as sleep,
        mock.patch.object(github_stats.time, "sleep", side_effect=AssertionError("blocking time.sleep")),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        yield sleep


class FakeResponse:
    def __init__(self, headers=None, payload=None, status=200):
        self.headers = headers or {}
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload


class FakeSession:
    def __init__(self, *responses):
        self._responses = list(responses)

    async def get(self, url, headers=None, params=None):
        return self._responses.pop(0)


class RateLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.queries = Queries("octocat", "token", None)

    async def pause(self, headers):
        """Run check_rate_limit with sleeping stubbed; returns the delays it asked for."""
        with stubbed_sleep() as sleep:
            await self.queries.check_rate_limit(headers)
        return [call.args[0] for call in sleep.await_args_list]

    async def test_sleeps_until_the_reset_time_when_nearly_exhausted(self):
        delays = await self.pause({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(time.time() + 30)})
        self.assertEqual(len(delays), 1)
        self.assertAlmostEqual(delays[0], 31, delta=2)

    async def test_waits_one_second_when_the_reset_time_has_passed(self):
        delays = await self.pause({"X-RateLimit-Remaining": "1", "X-RateLimit-Reset": str(time.time() - 500)})
        self.assertEqual(delays, [1])

    async def test_waits_a_minute_when_no_reset_time_is_given(self):
        delays = await self.pause({"X-RateLimit-Remaining": "0"})
        self.assertEqual(len(delays), 1)
        self.assertAlmostEqual(delays[0], 61, delta=2)

    async def test_does_not_sleep_while_requests_remain(self):
        for headers in ({"X-RateLimit-Remaining": "2"}, {"X-RateLimit-Remaining": "5000"}, {}):
            self.assertEqual(await self.pause(headers), [], headers)

    async def test_the_pause_does_not_stall_other_tasks(self):
        ticks = 0

        async def heartbeat():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1

        task = asyncio.create_task(heartbeat())
        with contextlib.redirect_stdout(io.StringIO()):
            await self.queries.check_rate_limit(
                {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(time.time() - 100)}
            )
        task.cancel()
        self.assertGreaterEqual(ticks, 10, "the event loop was blocked during the rate-limit pause")

    async def test_rest_queries_pause_on_rate_limit_headers(self):
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(time.time() + 10)}
        queries = Queries("octocat", "token", FakeSession(FakeResponse(headers, {"views": []})))
        with stubbed_sleep() as sleep:
            result = await queries.query_rest("/repos/octocat/a/traffic/views")
        self.assertEqual(result, {"views": []})
        self.assertEqual(len(sleep.await_args_list), 1)
        self.assertAlmostEqual(sleep.await_args.args[0], 11, delta=2)


class OwnedReposTests(unittest.IsolatedAsyncioTestCase):
    async def test_stars_and_forks_of_other_peoples_repos_are_left_out(self):
        def page(*repos):
            nodes = [{"nameWithOwner": n, "stargazers": {"totalCount": s}, "forkCount": f} for n, s, f in repos]
            return {"nodes": nodes, "pageInfo": {"hasNextPage": False}}

        viewer = {
            "name": "Octo Cat",
            "repositories": page(("OctoCat/mine", 5, 2), ("org/shared", 100, 50)),
            "repositoriesContributedTo": page(("someone/popular", 40000, 900)),
        }
        stats = Stats("octocat", "token", None)
        stats.queries.query = mock.AsyncMock(return_value={"data": {"viewer": viewer}})
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual((await stats.stargazers, await stats.forks), (5, 2))
        self.assertEqual(await stats.repos, {"OctoCat/mine", "org/shared", "someone/popular"})


class ViewsTests(unittest.IsolatedAsyncioTestCase):
    DENIED = {"message": "Must have push access to repository", "status": "403"}

    async def views(self, *payloads):
        stats = Stats("octocat", "token", FakeSession(*(FakeResponse(payload=p) for p in payloads)))
        stats._repos = {f"octocat/{i}" for i in range(len(payloads))}
        with contextlib.redirect_stderr(io.StringIO()):
            return await stats.views

    async def test_sums_readable_repos_and_skips_denied_ones(self):
        self.assertEqual(await self.views({"views": [{"count": 3}, {"count": 4}]}, self.DENIED), 7)

    async def test_reports_zero_when_traffic_is_readable_but_empty(self):
        self.assertEqual(await self.views({"views": []}, self.DENIED), 0)

    async def test_fails_instead_of_reporting_zero_when_every_repo_is_denied(self):
        with self.assertRaisesRegex(RuntimeError, "no traffic data"):
            await self.views(self.DENIED, self.DENIED)


if __name__ == "__main__":
    unittest.main()
