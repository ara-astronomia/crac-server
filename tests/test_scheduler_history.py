import asyncio
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from crac_protobuf import telescope_pb2 as t
from crac_protobuf.scheduler_pb2 import DeviceCommand, Plan, Run, StartRequest, Step

from crac_server.scheduler.engine import Engine, InvalidPlan


def telescope(action):
    return DeviceCommand(telescope=t.TelescopeRequest(action=action))


def command(cmd):
    return Step(command=cmd)


def start_request(key, *steps):
    return StartRequest(request_id=key, plan=Plan(name="Night", steps=steps))


def make_engine(history_path):
    devices = Mock()
    devices.issue = AsyncMock()
    devices.confirmed = AsyncMock(return_value=True)
    return Engine(devices, interval=0.005, history_path=history_path)


class PersistentHistoryTests(IsolatedAsyncioTestCase):
    """The idempotency history survives a restart: a retry with the same
    request_id returns the original run instead of re-executing the plan."""

    async def test_retry_after_restart_returns_the_original_run(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "scheduler_history.json"
            first = make_engine(path)
            first.start(start_request("abc", command(telescope(t.PARK_POSITION))))
            await asyncio.wait_for(first.task, 2)
            await first.close()
            original_run_id = first.run.run_id
            self.assertEqual(first.run.state, Run.COMPLETED)
            self.assertTrue(path.exists())

            restarted = make_engine(path)
            self.addAsyncCleanup(restarted.close)
            result = restarted.start(start_request("abc", command(telescope(t.PARK_POSITION))))
            self.assertEqual(result.run_id, original_run_id)
            self.assertEqual(result.state, Run.COMPLETED)
            self.assertIsNone(restarted.task)

    async def test_same_key_with_a_different_plan_is_rejected_after_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "scheduler_history.json"
            first = make_engine(path)
            first.start(start_request("abc", command(telescope(t.PARK_POSITION))))
            await asyncio.wait_for(first.task, 2)
            await first.close()

            restarted = make_engine(path)
            self.addAsyncCleanup(restarted.close)
            with self.assertRaises(InvalidPlan):
                restarted.start(start_request("abc", command(telescope(t.FLAT_POSITION))))

    async def test_expired_entries_are_dropped_on_load(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "scheduler_history.json"
            old_ms = int((time.time() - 25 * 3600) * 1000)
            path.write_text(json.dumps({"version": 1, "entries": [{
                "request_id": "old",
                "plan_sha256": "x",
                "run": {"run_id": "oldrun", "state": "COMPLETED"},
                "updated_unix_ms": old_ms,
            }]}), encoding="utf-8")
            engine = make_engine(path)
            self.addAsyncCleanup(engine.close)
            self.assertNotIn("old", engine.history)
            result = engine.start(start_request("old", command(telescope(t.PARK_POSITION))))
            self.assertNotEqual(result.run_id, "oldrun")

    async def test_without_history_path_nothing_is_written(self):
        engine = make_engine(None)
        self.addAsyncCleanup(engine.close)
        engine.start(start_request("abc", command(telescope(t.PARK_POSITION))))
        await asyncio.wait_for(engine.task, 2)
        self.assertIsNone(engine.history_path)

    async def test_history_file_is_valid_json_with_the_expected_shape(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "scheduler_history.json"
            engine = make_engine(path)
            engine.start(start_request("abc", command(telescope(t.PARK_POSITION))))
            await asyncio.wait_for(engine.task, 2)
            await engine.close()
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["version"], 1)
            entry = data["entries"][0]
            self.assertEqual(entry["request_id"], "abc")
            self.assertEqual(len(entry["plan_sha256"]), 64)
            self.assertEqual(entry["run"]["state"], "COMPLETED")
