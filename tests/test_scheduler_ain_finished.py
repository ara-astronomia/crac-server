import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from crac_protobuf.scheduler_pb2 import (
    AinSequence, Plan, Run, StartRequest, Step, Wait as W,
)

from crac_server.scheduler.engine import Engine

SCRIPT = "var sequence = new Sequence();\nsequence.wait(1);\nsequence.start();"


def background_then_wait(timeout=5):
    return StartRequest(request_id="bg", plan=Plan(name="BG", steps=[
        Step(ain=AinSequence(filename="seq.js", source=SCRIPT, background=True)),
        Step(wait=W(condition=W.AIN_FINISHED, timeout_seconds=timeout)),
    ]))


class AinFinishedTests(IsolatedAsyncioTestCase):
    """Background Ain sequence + WAIT AIN_FINISHED: the wait must query the
    running sequence, never relaunch it."""

    async def test_wait_queries_the_sequence_without_relaunching(self):
        session = Mock()
        session.started = True
        session.sent = True
        session.uses_mount = False
        session.uses_camera = False
        session.paused = False
        session.fraction = None
        session.item = AinSequence(filename="seq.js", source=SCRIPT, background=True)
        session.start = AsyncMock()
        session.read_progress = AsyncMock(return_value=(True, "done"))
        session.control = AsyncMock()

        devices = Mock()
        devices.issue = AsyncMock()
        devices.confirmed = AsyncMock(return_value=True)
        agents = Mock()
        agents.saving = False

        engine = Engine(devices, agents=agents, interval=0.005)
        self.addAsyncCleanup(engine.close)
        with patch("crac_server.scheduler.engine.Session", return_value=session), \
                patch("crac_server.scheduler.engine.NativeSession", return_value=session):
            engine.start(background_then_wait())
            await asyncio.wait_for(engine.task, 2)

        self.assertEqual(engine.run.state, Run.COMPLETED)
        session.start.assert_awaited_once()
        session.read_progress.assert_awaited()
        self.assertIsNone(engine.ain)

    async def test_wait_timeout_pauses_instead_of_relaunching(self):
        session = Mock()
        session.started = True
        session.sent = True
        session.uses_mount = False
        session.uses_camera = False
        session.paused = False
        session.fraction = None
        session.item = AinSequence(filename="seq.js", source=SCRIPT, background=True)
        session.start = AsyncMock()
        session.read_progress = AsyncMock(return_value=(False, "running"))
        session.control = AsyncMock()

        devices = Mock()
        devices.issue = AsyncMock()
        devices.confirmed = AsyncMock(return_value=True)
        agents = Mock()
        agents.saving = False

        engine = Engine(devices, agents=agents, interval=0.005)
        self.addAsyncCleanup(engine.close)
        with patch("crac_server.scheduler.engine.Session", return_value=session), \
                patch("crac_server.scheduler.engine.NativeSession", return_value=session):
            engine.start(background_then_wait(timeout=1))
            for _ in range(300):
                await asyncio.sleep(0.01)
                if engine.run.state == Run.PAUSED:
                    break
            self.assertEqual(engine.run.state, Run.PAUSED)
            session.start.assert_awaited_once()
