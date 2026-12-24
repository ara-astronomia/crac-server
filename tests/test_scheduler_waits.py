import asyncio
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from crac_server.scheduler.waits import wait_condition, wait_delay, wait_until


class SchedulerWaitTests(IsolatedAsyncioTestCase):
    async def test_next_park_ignores_initial_park_and_unknown(self):
        samples = iter([True, None, True, False, None, True])
        await wait_condition(samples.__next__, timeout=1,
                             require_transition=True, interval=0.001)
        self.assertEqual(list(samples), [])

    async def test_current_state_is_enough_by_default(self):
        await wait_condition(lambda: True, timeout=1)

    async def test_lost_data_times_out(self):
        with self.assertRaises(TimeoutError):
            await wait_condition(lambda: None, timeout=0.01)

    async def test_cancel_pending_condition(self):
        task = asyncio.create_task(wait_condition(lambda: False, timeout=60))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_invalid_delay(self):
        for value in (-1, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                await wait_delay(value)

    async def test_absolute_time_requires_timezone(self):
        with self.assertRaises(ValueError):
            await wait_until(datetime(2026, 12, 22))

    async def test_cross_midnight(self):
        target = datetime(2026, 12, 23, tzinfo=UTC)
        with patch('crac_server.scheduler.waits.datetime') as clock, \
                patch('crac_server.scheduler.waits.asyncio.sleep') as sleep:
            clock.now.side_effect = [target - timedelta(seconds=1), target]
            await wait_until(target)
            sleep.assert_awaited_once_with(1.0)
