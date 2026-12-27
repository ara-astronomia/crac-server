import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from crac_protobuf import roof_pb2 as r, telescope_pb2 as t
from crac_protobuf.scheduler_pb2 import (
    AinSequence, DeviceCommand, IndigoAgentCommand, Plan, Run, StartRequest, Step,
)

from crac_server.scheduler.ain import Session
from crac_server.scheduler.engine import Blocked, Engine
from crac_server.service.emergency_closure import EmergencyClosureProcedure

AGENT = "Scripting Agent"
RUN = "AGENT_SCRIPTING_RUN_SCRIPT"
STATE = "SEQUENCE_STATE"
NAME = "SEQUENCE_NAME"


def telescope(action):
    return DeviceCommand(telescope=t.TelescopeRequest(action=action))


def roof(action):
    return DeviceCommand(roof=r.RoofRequest(action=action))


def indigo_agent(device, connect):
    return DeviceCommand(indigo_agent=IndigoAgentCommand(device=device, connect=connect))


def command(cmd):
    return Step(command=cmd)


def start_request(*steps):
    return StartRequest(request_id="test", plan=Plan(name="Night", steps=steps))


class IndigoCommandTests(IsolatedAsyncioTestCase):
    """The INDIGO Agent branch of Engine._command: issue plus the confirmed
    polling loop, which no other test executes."""

    async def asyncSetUp(self):
        self.devices = Mock()
        self.devices.issue = AsyncMock()
        self.agents = Mock()
        self.agents.saving = False
        self.agents.issue = AsyncMock()
        self.agents.confirmed = AsyncMock(side_effect=[False, False, True])
        self.engine = Engine(self.devices, agents=self.agents, interval=0.005)
        self.addAsyncCleanup(self.engine.close)

    async def test_indigo_command_issues_and_polls_until_confirmed(self):
        cmd = indigo_agent(IndigoAgentCommand.MOUNT, True)
        self.engine.start(start_request(command(cmd)))
        await asyncio.wait_for(self.engine.task, 2)
        self.assertEqual(self.engine.run.state, Run.COMPLETED)
        self.agents.issue.assert_awaited_once()
        self.assertEqual(self.agents.issue.await_args.args[0], cmd.indigo_agent)
        self.assertEqual(self.agents.confirmed.await_count, 3)
        self.devices.issue.assert_not_awaited()

    async def test_indigo_command_without_agents_fails_the_run(self):
        self.engine.agents = None
        self.engine.start(start_request(command(indigo_agent(IndigoAgentCommand.MOUNT, True))))
        await asyncio.wait_for(self.engine.task, 2)
        self.assertEqual(self.engine.run.state, Run.FAILED)
        self.assertIn("Agent INDIGO non configurati", self.engine.run.detail)

    async def test_indigo_command_confirmation_timeout_fails_the_run(self):
        self.agents.confirmed = AsyncMock(return_value=False)
        self.engine.command_timeout = 0.05
        self.engine.start(start_request(command(indigo_agent(IndigoAgentCommand.MOUNT, True))))
        await asyncio.wait_for(self.engine.task, 2)
        self.assertEqual(self.engine.run.state, Run.FAILED)
        self.assertEqual(self.engine.run.detail, "Timeout del comando")


class EmergencyStopTests(IsolatedAsyncioTestCase):
    """report(critical=True) must reach engine.stop through on_critical,
    the same wiring register() builds in runtime.py."""

    async def test_critical_trigger_stops_the_active_run(self):
        devices = Mock()
        devices.issue = AsyncMock()
        devices.confirmed = AsyncMock(return_value=False)
        engine = Engine(devices, interval=0.005, command_timeout=30)
        self.addAsyncCleanup(engine.close)
        engine.start(start_request(command(telescope(t.PARK_POSITION))))
        await asyncio.sleep(0.02)
        self.assertEqual(engine.run.state, Run.RUNNING)

        with patch("crac_server.service.emergency_closure.Config") as config, \
                patch("crac_server.service.emergency_closure.roof") as roof:
            config.getRequiredFloat.return_value = 1.0
            procedure = EmergencyClosureProcedure()
            procedure._start = Mock()
            procedure.on_critical = lambda: engine.stop("Emergency closure")
            procedure.report("weather", critical=True)

        self.assertEqual(engine.run.state, Run.STOPPED)
        self.assertEqual(engine.run.detail, "Emergency closure")
        procedure._start.assert_called_once()


class BlockedFailureTests(IsolatedAsyncioTestCase):
    """A Blocked raised mid-run by the devices interlocks must end the run
    in FAILED with the blocker message, not leave it RUNNING."""

    async def test_blocked_during_command_fails_the_run(self):
        devices = Mock()
        devices.check = Mock(side_effect=[None, Blocked("Weather or UPS do not allow opening")])
        devices.issue = AsyncMock()
        devices.confirmed = AsyncMock(return_value=False)
        engine = Engine(devices, interval=0.005, command_timeout=30)
        self.addAsyncCleanup(engine.close)
        engine.start(start_request(command(roof(r.OPEN))))
        await asyncio.wait_for(engine.task, 2)
        self.assertEqual(engine.run.state, Run.FAILED)
        self.assertIn("Weather or UPS do not allow opening", engine.run.detail)


class SessionLifecycleTests(IsolatedAsyncioTestCase):
    """Real Session.prepare/launch/control against a fake INDIGO bus."""

    SCRIPT = "var sequence = new Sequence();\nsequence.wait(1);\nsequence.start();"

    def make_session(self):
        self.vectors = {}
        self.sent = []

        def send(message):
            self.sent.append(message)
            if "AGENT_ABORT_PROCESS" in str(message):
                self.vectors[AGENT, STATE] = {"state": "Ok", "items": []}
            return True

        agents = Mock()
        agents.names = {}
        agents.mount_name = "Mount"
        agents.client.send = Mock(side_effect=send)
        agents.get = Mock(side_effect=lambda d, n: self.vectors.get((d, n)))
        agents.refresh = AsyncMock(side_effect=lambda pairs, timeout=1.5: {
            pair: self.vectors.get(pair, {"state": "Idle", "items": []}) for pair in pairs})
        session = Session(agents, AinSequence(filename="test.js", source=self.SCRIPT))
        session.tag = "TEST-TAG"
        return session

    def bus_ready(self):
        self.vectors[AGENT, RUN] = {"state": "Idle", "items": []}
        self.vectors[AGENT, STATE] = {"state": "Idle", "items": []}
        self.vectors[AGENT, NAME] = {"items": [{"name": "NAME", "value": "TEST-TAG"}]}

    async def test_prepare_launch_and_abort(self):
        session = self.make_session()
        self.bus_ready()
        await session.start(AsyncMock())
        self.assertTrue(session.sent)
        self.assertTrue(session.started)
        self.assertTrue(session.owned())
        self.assertTrue(any("newTextVector" in m for m in self.sent))

        self.vectors[AGENT, STATE] = {"state": "Busy", "items": []}
        await session.control(abort=True)
        self.assertTrue(any("AGENT_ABORT_PROCESS" in str(m) for m in self.sent))

    async def test_launch_not_confirmed_raises(self):
        session = self.make_session()
        self.bus_ready()
        self.vectors[AGENT, NAME] = {"items": [{"name": "NAME", "value": "OTHER"}]}
        with patch("asyncio.sleep", new=AsyncMock()):
            with self.assertRaises(Exception) as ctx:
                await session.start(AsyncMock())
        self.assertIn("Lancio non confermato", str(ctx.exception))
