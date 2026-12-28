from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from crac_protobuf.scheduler_pb2 import (
    DeviceCommand, DeviceSelection, IndigoAgentCommand, Plan, Step)

from crac_server.scheduler.agents import AgentDevices, FIELDS, SLOTS
from crac_server.scheduler.engine import Blocked, InvalidPlan, validate


def camera_connect():
    return IndigoAgentCommand(device=IndigoAgentCommand.CAMERA, connect=True)


class AgentTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda f,*a:f(*a))))
        self.path = Path(self.enterContext(TemporaryDirectory())) / "dispositivi.ini"
        self.camera = "Camera 100% @ local"
        self.vectors = {}
        for agent, name, _ in SLOTS.values():
            self.vectors[agent, "AGENT_START_PROCESS"] = dict(state="Ok")
            self.vectors[agent, name] = dict(state="Ok", rule="OneOfMany", perm="rw",
                                            items=[dict(name="NONE", value=True),
                                                   dict(name=self.camera, value=False)])
        self.vectors[self.camera,"CONNECTION"] = dict(
            state="Ok",items=[dict(name="DISCONNECTED",value=True)])
        self.client = Mock()
        self.client.get_property.side_effect = lambda a,n,timeout: self.vectors.get((a,n))
        self.writes = []

        def send(message):
            if "getProperties" in message:
                request = message["getProperties"]
                pair = request["device"], request["name"]
                if pair in self.vectors:
                    self.vectors[pair] = dict(self.vectors[pair])
            else:
                self.writes.append(message)
            return True

        self.client.send.side_effect = send
        self.agents = AgentDevices(self.client, self.path, "Mount")
        self.engine = SimpleNamespace(busy=False)
        self.request = DeviceSelection(names=dict.fromkeys(FIELDS,""), revision=self.agents.revision())
        self.request.names["camera"] = self.camera

    async def test_store_and_reload_without_commands(self):
        await self.agents.save(self.request, self.engine)
        saved = AgentDevices(self.client, self.path, "Other mount")
        self.assertEqual(saved.names["camera"],self.camera)
        self.assertEqual(saved.names["mount"],"Other mount")
        self.assertNotIn("Mount",self.path.read_text())
        self.assertFalse(self.writes)
        with self.assertRaises(Blocked):
            await self.agents.save(self.request,self.engine)

    async def test_duplicate_and_unknown_rejected(self):
        self.request.names["guide_camera"] = self.camera
        with self.assertRaises(InvalidPlan):
            await self.agents.save(self.request, self.engine)
        self.request.names["guide_camera"] = "Unknown"
        with self.assertRaises(InvalidPlan):
            await self.agents.save(self.request, self.engine)
        self.assertFalse(self.path.exists())

    async def test_no_change_while_busy(self):
        self.engine.busy = True
        with self.assertRaises(Blocked):
            await self.agents.save(self.request,self.engine)
        self.assertFalse(self.path.exists())

    async def test_missing_role_and_changed_revision(self):
        plan = Plan(name="test", steps=[Step(command=DeviceCommand(indigo_agent=camera_connect()))])
        result = validate(plan)
        self.agents.validate(plan,result)
        self.assertFalse(result.valid)
        plan.device_revision = self.agents.revision()
        await self.agents.save(self.request,self.engine)
        result = validate(plan)
        self.agents.validate(plan,result)
        self.assertFalse(result.valid)

    async def test_never_take_over_assignment(self):
        await self.agents.save(self.request,self.engine)
        self.vectors["Imager Agent","FILTER_CCD_LIST"]["items"][0]["name"] = "Other"
        with self.assertRaises(Blocked):
            await self.agents.issue(camera_connect(), AsyncMock(), Mock())
        self.assertFalse(self.writes)

    async def test_reuse_selected_camera(self):
        await self.agents.save(self.request,self.engine)
        items = self.vectors["Imager Agent","FILTER_CCD_LIST"]["items"]
        items[0]["value"], items[1]["value"] = False,True
        self.vectors[self.camera,"CONNECTION"]["items"][0]["name"] = "CONNECTED"
        await self.agents.issue(camera_connect(), AsyncMock(), Mock())
        self.assertFalse(self.writes)

    async def test_busy_process_prevents_write(self):
        await self.agents.save(self.request,self.engine)
        self.vectors["Imager Agent","AGENT_START_PROCESS"]["state"] = "Busy"
        with self.assertRaises(Blocked):
            await self.agents.issue(camera_connect(), AsyncMock(), Mock())
        self.assertFalse(self.writes)

    async def test_connect_retries_on_alert_then_succeeds(self):
        await self.agents.save(self.request, self.engine)
        command = camera_connect()
        await self.agents.issue(command, AsyncMock(), Mock())
        self.assertEqual(len(self.writes), 1)
        listing = self.vectors["Imager Agent", "FILTER_CCD_LIST"]
        listing["state"] = "Alert"
        sent, device, target, started = self.agents.pending
        self.agents.pending = (sent, device, target, started - 10)
        self.assertFalse(await self.agents.confirmed(command))
        self.assertEqual(len(self.writes), 2)
        listing["state"] = "Ok"
        items = listing["items"]
        items[0]["value"], items[1]["value"] = False, True
        self.vectors[self.camera, "CONNECTION"] = dict(
            state="Ok", items=[dict(name="CONNECTED", value=True)]
        )
        self.vectors["Imager Agent", "CCD_EXPOSURE"] = dict(state="Ok")
        self.assertTrue(await self.agents.confirmed(command))

    async def test_connect_throttle_suppresses_resend_within_interval(self):
        await self.agents.save(self.request, self.engine)
        command = camera_connect()
        await self.agents.issue(command, AsyncMock(), Mock())
        listing = self.vectors["Imager Agent", "FILTER_CCD_LIST"]
        listing["state"] = "Alert"
        sent, device, target, started = self.agents.pending
        self.agents.pending = (sent, device, target, started - 10)
        self.assertFalse(await self.agents.confirmed(command))
        self.assertEqual(len(self.writes), 2)
        self.assertFalse(await self.agents.confirmed(command))
        self.assertEqual(len(self.writes), 2)
        self.agents.pending = (sent, device, target, started - 16)
        self.assertFalse(await self.agents.confirmed(command))
        self.assertEqual(len(self.writes), 3)

    async def test_connect_resend_timestamp_resets_on_new_issue(self):
        await self.agents.save(self.request, self.engine)
        command = camera_connect()
        await self.agents.issue(command, AsyncMock(), Mock())
        self.agents.last_resend = 99.0
        await self.agents.issue(command, AsyncMock(), Mock())
        self.assertEqual(self.agents.last_resend, 0.0)
        self.assertEqual(len(self.writes), 2)

    async def test_connect_resend_send_failure_raises(self):
        await self.agents.save(self.request, self.engine)
        command = camera_connect()
        await self.agents.issue(command, AsyncMock(), Mock())
        listing = self.vectors["Imager Agent", "FILTER_CCD_LIST"]
        listing["state"] = "Alert"
        sent, device, target, started = self.agents.pending
        self.agents.pending = (sent, device, target, started - 10)
        self.client.send.side_effect = lambda message: False
        with self.assertRaises(Blocked) as ctx:
            await self.agents.confirmed(command)
        self.assertIn("Invio fallito", str(ctx.exception))

    async def test_connect_alert_raises_after_the_bound(self):
        await self.agents.save(self.request, self.engine)
        command = camera_connect()
        await self.agents.issue(command, AsyncMock(), Mock())
        listing = self.vectors["Imager Agent", "FILTER_CCD_LIST"]
        listing["state"] = "Alert"
        sent, device, target, started = self.agents.pending
        self.agents.pending = (sent, device, target, started - 200)
        with self.assertRaises(Blocked) as ctx:
            await self.agents.confirmed(command)
        self.assertIn("errore su", str(ctx.exception))

    async def test_over_bound_without_alert_raises_no_confirmation(self):
        await self.agents.save(self.request, self.engine)
        command = camera_connect()
        await self.agents.issue(command, AsyncMock(), Mock())
        sent, device, target, started = self.agents.pending
        self.agents.pending = (sent, device, target, started - 200)
        with self.assertRaises(Blocked) as ctx:
            await self.agents.confirmed(command)
        self.assertIn("Nessuna conferma", str(ctx.exception))

    async def test_confirm_with_mismatched_pending_raises(self):
        await self.agents.save(self.request, self.engine)
        await self.agents.issue(camera_connect(), AsyncMock(), Mock())
        other = IndigoAgentCommand(
            device=IndigoAgentCommand.MOUNT, connect=True
        )
        with self.assertRaises(Blocked) as ctx:
            await self.agents.confirmed(other)
        self.assertIn("Nessuna conferma", str(ctx.exception))

    async def test_disconnect_alert_raises_without_retry(self):
        await self.agents.save(self.request, self.engine)
        command = IndigoAgentCommand(
            device=IndigoAgentCommand.CAMERA, connect=False
        )
        await self.agents.issue(command, AsyncMock(), Mock())
        writes = len(self.writes)
        listing = self.vectors["Imager Agent", "FILTER_CCD_LIST"]
        listing["state"] = "Alert"
        with self.assertRaises(Blocked):
            await self.agents.confirmed(command)
        self.assertEqual(len(self.writes), writes)
