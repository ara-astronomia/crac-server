import asyncio
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import ANY, AsyncMock, Mock, call, patch

import grpc
from crac_protobuf import button_pb2 as b, cover_mirror_pb2 as m
from crac_protobuf import curtains_pb2 as c, roof_pb2 as r, telescope_pb2 as t
from crac_protobuf.scheduler_pb2 import (
    ControlRequest as Control, CurrentRequest, DeviceCommand, Plan, Run,
    StartRequest, Step, Wait as W, QUICK_OPEN, QUICK_CLOSE, QUICK_NONE,
)

from crac_server.scheduler.devices import Observatory, Blocked
from crac_server.scheduler.engine import Engine, InvalidPlan, validate
from crac_server.service.scheduler_service import SchedulerService


def telescope(action, autolight=False):
    return DeviceCommand(telescope=t.TelescopeRequest(action=action, autolight=autolight))


def button(kind, action):
    return DeviceCommand(button=b.ButtonRequest(type=kind, action=action))


def roof(action):
    return DeviceCommand(roof=r.RoofRequest(action=action))


def mirror(action):
    return DeviceCommand(cover_mirror=m.CoverMirrorRequest(action=action))


def command(cmd):
    return Step(command=cmd)


def wait(kind, transition=False):
    return Step(wait=W(condition=kind, timeout_seconds=1, require_transition=transition))


def request(*steps, key="test"):
    return StartRequest(request_id=key, plan=Plan(name="Night", steps=steps))


class SequenceTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.devices = Mock()
        self.devices.quick_action.return_value = (QUICK_OPEN, "Closed")
        self.devices.issue = AsyncMock()
        self.devices.confirmed = AsyncMock(return_value=True)
        self.devices.condition = AsyncMock(return_value=True)
        self.engine = Engine(self.devices, interval=0.005)
        self.addAsyncCleanup(self.engine.close)
        self.service = SchedulerService(self.engine)

    def control(self, action):
        return self.engine.control(Control(run_id=self.engine.run.run_id, action=action))

    async def until(self, predicate):
        async with asyncio.timeout(2):
            while not predicate():
                await asyncio.sleep(.002)

    async def test_shortcut_rechecks_permission_and_excludes_other_clients(self):
        req = request(command(button(b.TELE_SWITCH, b.TURN_ON)))
        req.quick_action = QUICK_OPEN
        self.assertEqual(self.engine.dashboard().available_action, QUICK_OPEN)
        self.devices.quick_action.return_value = (QUICK_CLOSE, "Open")
        with self.assertRaises(Blocked):
            self.engine.start(req)
        self.devices.issue.assert_not_called()
        self.devices.quick_action.return_value = (QUICK_OPEN, "Closed")
        self.engine.start(req)
        self.assertEqual(self.engine.dashboard().available_action, QUICK_NONE)
        req.request_id = "another-browser"
        with self.assertRaises(Blocked):
            self.engine.start(req)
        self.control(Control.PAUSE)
        self.assertEqual(self.engine.dashboard().available_action, QUICK_NONE)
        self.control(Control.STOP)

    async def test_gantt_freezes_delay_and_resets_fraction_for_manual_wait(self):
        self.engine.start(request(Step(wait=W(delay_seconds=1)), wait(W.MANUAL)))
        await self.until(lambda: self.engine.run.step_fraction > .05)
        self.control(Control.PAUSE)
        run = self.engine.dashboard()
        self.assertGreater(run.started_unix_ms, 0)
        await asyncio.sleep(.03)
        self.assertEqual(self.engine.dashboard().step_fraction, run.step_fraction)
        self.control(Control.RESUME)
        await self.until(lambda: self.engine.run.state == Run.PAUSED)
        self.assertEqual(self.engine.run.step_number, 2)
        self.assertFalse(self.engine.dashboard().HasField("step_fraction"))
        self.control(Control.RESUME)
        await self.engine.task
        self.assertEqual(self.engine.current().step_fraction, 1)

    async def test_validation_never_operates_devices(self):
        invalid = [Step(), command(DeviceCommand()), command(telescope(t.SYNC)), wait(0),
                   Step(wait=W(delay_seconds=0)), Step(wait=W(until_unix_ms=1)),
                   Step(wait=W(condition=W.PARKED)),
                   command(telescope(t.TELESCOPE_CONNECT, autolight=True))]
        for step in invalid:
            data = request(step)
            self.assertFalse((await self.service.Validate(data.plan, None)).valid)
            with self.assertRaises(InvalidPlan):
                self.engine.start(data)
        self.assertFalse(self.devices.mock_calls)

    async def test_duplicate_start_and_concurrent_run(self):
        req = request(wait(W.MANUAL))
        run = await self.service.Start(req, None)
        self.assertEqual(self.engine.start(req).run_id, run.run_id)
        with self.assertRaises(InvalidPlan):
            self.engine.start(request(command(telescope(t.PARK_POSITION))))
        with self.assertRaises(Blocked):
            self.engine.start(request(command(telescope(t.PARK_POSITION)), key="other"))
        await self.until(lambda: self.engine.run.state == Run.PAUSED)
        self.control(Control.RESUME)
        await self.engine.task
        self.assertEqual(self.engine.start(req).state, Run.COMPLETED)
        self.assertEqual((await self.service.Current(CurrentRequest(), None)).state, Run.COMPLETED)

    async def test_timeout_pauses_retry_same_condition(self):
        self.devices.condition.return_value = None
        self.engine.start(request(wait(W.PARKED), command(button(b.FLAT_LIGHT, b.TURN_OFF))))
        await self.until(lambda: self.engine.run.state == Run.PAUSED)
        self.devices.issue.assert_not_called()
        self.devices.condition.return_value = True
        self.control(Control.RESUME)
        await self.engine.task
        self.assertEqual(self.engine.run.state, Run.COMPLETED)
        self.devices.issue.assert_awaited_once()

    async def test_pause_does_not_repeat_or_advance_command(self):
        self.devices.confirmed.return_value = False
        self.engine.start(request(command(telescope(t.PARK_POSITION)),
                                  command(button(b.FLAT_LIGHT, b.TURN_OFF))))
        await self.until(lambda: self.devices.confirmed.called)
        self.control(Control.PAUSE)
        self.devices.confirmed.return_value = True
        await asyncio.sleep(.02)
        self.devices.issue.assert_awaited_once()
        self.control(Control.RESUME)
        await self.engine.task
        self.devices.issue.assert_has_awaits([
            call(telescope(t.PARK_POSITION), ANY),
            call(button(b.FLAT_LIGHT, b.TURN_OFF), ANY),
        ])

    async def test_emergency_while_paused(self):
        self.engine.start(request(wait(W.MANUAL), command(roof(r.OPEN))))
        await self.until(lambda: self.engine.run.state == Run.PAUSED)
        self.engine.stop("Emergency")
        await self.engine.task
        self.assertEqual(self.engine.run.state, Run.STOPPED)
        self.devices.issue.assert_not_called()

    async def test_next_park_requires_known_false(self):
        self.devices.condition.side_effect = [True, None, False, None, True]
        self.engine.start(request(wait(W.PARKED, True)))
        await self.engine.task
        self.assertEqual(self.devices.condition.await_count, 5)
        self.assertEqual(self.engine.run.state, Run.COMPLETED)

    async def test_stop_delay_and_stale_control(self):
        self.engine.start(request(Step(wait=W(delay_seconds=3600)), command(roof(r.OPEN))))
        await asyncio.sleep(.01)
        with self.assertRaises(Blocked):
            self.engine.control(Control(run_id="wrong", action=Control.STOP))
        self.control(Control.STOP)
        await asyncio.wait_for(self.engine.task, .2)
        self.devices.issue.assert_not_called()

    async def test_reject_invalid_rpc(self):
        context = AsyncMock()
        await self.service.Start(StartRequest(), context)
        context.abort.assert_awaited_once_with(grpc.StatusCode.INVALID_ARGUMENT, ANY)

    async def test_dated_wait_and_command_timeout(self):
        self.engine.command_timeout = .02
        self.devices.confirmed.return_value = False
        target = int(time.time()*1000)+50
        self.engine.start(request(Step(wait=W(until_unix_ms=target)),
                                  command(telescope(t.FLAT_POSITION)),
                                  command(button(b.FLAT_LIGHT, b.TURN_ON))))
        with self.assertLogs("crac_server.scheduler.engine", level="ERROR"):
            await self.engine.task
        self.assertGreaterEqual(time.time()*1000, target)
        self.assertEqual(self.engine.run.state, Run.FAILED)
        self.devices.issue.assert_awaited_once()


class DeviceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("asyncio.to_thread", new=AsyncMock(side_effect=lambda fn: fn())))
        self.mount = SimpleNamespace(
            status=t.PARKED, polling=True, aa_coords=t.AltazimutalCoords(alt=1, az=359),
            speed=t.SPEED_NOT_TRACKING, movement_failed=False,
            seconds_since_last_reading=lambda: 0)
        self.roof = Mock(sensors_inconsistent=False)
        self.roof.get_status.return_value = r.ROOF_CLOSED
        self.curtain = Mock()
        self.curtain.get_status.return_value = c.CURTAIN_DISABLED
        self.mirror = Mock()
        self.mirror.get_status.return_value = m.COVER_MIRROR_CLOSED
        self.switches = {k: Mock() for k in ("TELE_SWITCH", "CCD_SWITCH", "FLAT_LIGHT", "DOME_LIGHT")}
        for key, switch in self.switches.items():
            switch.get_status.return_value = b.ON if key == "TELE_SWITCH" else b.OFF
        self.services = {key: AsyncMock() for key in ("button", "mount", "roof", "curtains")}
        self.devices = Observatory(
            mount=self.mount, roof=self.roof, mirror=self.mirror,
            curtains=(self.curtain, self.curtain), switches=self.switches,
            emergency=lambda: False, blocked=lambda: False, services=self.services,
            max_age=5, max_alt=10, connection=lambda: None, park_ready=lambda: True)

    def test_mount_sequence_requires_open_roof_and_live_telemetry(self):
        with self.assertRaises(Blocked):
            self.devices.check_ain_mount(True)
        self.roof.get_status.return_value = r.ROOF_OPENED
        self.devices.check_ain_mount(True)
        self.mount.speed = t.SPEED_SLEWING
        self.devices.check_ain_mount()
        with self.assertRaises(Blocked):
            self.devices.check_ain_mount(True)
        self.mount.speed = t.SPEED_TRACKING
        self.devices.blocked = lambda: True
        with self.assertRaises(Blocked):
            self.devices.check_ain_mount()
        self.devices.blocked = lambda: False
        self.mount.polling = False
        with self.assertRaises(Blocked):
            self.devices.check_ain_mount()

    def test_shortcuts_follow_equipment_and_interlocks(self):
        action = lambda: self.devices.quick_action()[0]
        self.assertEqual(action(), QUICK_CLOSE)
        self.roof.get_status.return_value = r.ROOF_OPENED
        self.assertEqual(action(), QUICK_CLOSE)
        self.switches["FLAT_LIGHT"].get_status.return_value = b.ON
        self.assertEqual(action(), QUICK_NONE)
        self.switches["FLAT_LIGHT"].get_status.return_value = b.OFF
        self.mount.polling = False
        self.assertEqual(action(), QUICK_NONE)
        self.switches["TELE_SWITCH"].get_status.return_value = b.OFF
        self.roof.get_status.return_value = r.ROOF_OPENING
        self.assertEqual(action(), QUICK_NONE)
        self.roof.get_status.return_value = r.ROOF_CLOSED
        self.assertEqual(action(), QUICK_OPEN)
        self.devices.blocked = lambda: True
        self.assertEqual(action(), QUICK_NONE)
        self.devices.emergency = lambda: True
        self.assertEqual(action(), QUICK_NONE)

    def test_closed_roof_with_supplies_on_explains_recovery(self):
        self.mount.polling = False
        action, message = self.devices.quick_action()
        self.assertEqual(action, QUICK_NONE)
        self.assertIn("Alimentatori ancora accesi", message)
        self.switches["TELE_SWITCH"].get_status.return_value = b.OFF
        self.switches["CCD_SWITCH"].get_status.return_value = b.ON
        action, message = self.devices.quick_action()
        self.assertEqual(action, QUICK_NONE)
        self.assertIn("Alimentatori ancora accesi", message)
        self.switches["CCD_SWITCH"].get_status.return_value = b.OFF
        self.assertEqual(self.devices.quick_action(), (QUICK_OPEN, "Osservatorio chiuso"))

    async def test_park_alone_is_insufficient(self):
        self.assertTrue(await self.devices.condition(W.PARKED))
        self.mount.speed = t.SPEED_SLEWING
        self.assertFalse(await self.devices.condition(W.PARKED))
        self.mount.speed = t.SPEED_NOT_TRACKING
        self.mount.aa_coords.alt = 15
        self.assertFalse(await self.devices.condition(W.PARKED))
        self.mount.seconds_since_last_reading = lambda: 100
        self.assertIsNone(await self.devices.condition(W.PARKED))

    async def test_lost_is_not_indigo_disconnect(self):
        self.mount.status = t.LOST
        self.assertIsNone(await self.devices.condition(W.INDIGO_DISCONNECTED))
        self.devices.connection = lambda: False
        self.assertTrue(await self.devices.condition(W.INDIGO_DISCONNECTED))

    async def test_mock_without_mirror_keeps_roof_interlock(self):
        self.mount.polling = False
        self.mirror.get_status.return_value = m.COVER_MIRROR_OPENED
        cmd = button(b.TELE_SWITCH, b.TURN_OFF)
        with self.assertRaises(Blocked):
            await self.devices.issue(cmd, self.devices.check)
        self.devices.mirror = None
        self.roof.get_status.return_value = r.ROOF_OPENED
        with self.assertRaises(Blocked):
            await self.devices.issue(cmd, self.devices.check)
        self.roof.get_status.return_value = r.ROOF_CLOSED
        await self.devices.issue(cmd, self.devices.check)
        self.services["button"].SetAction.assert_awaited_once()

    async def test_shutdown_interlocks(self):
        self.roof.get_status.return_value = r.ROOF_OPENED
        for cmd in (telescope(t.TELESCOPE_DISCONNECT), button(b.TELE_SWITCH, b.TURN_OFF),
                    button(b.CCD_SWITCH, b.TURN_OFF)):
            with self.assertRaises(Blocked):
                await self.devices.issue(cmd, self.devices.check)
        self.services["button"].SetAction.assert_not_called()

    async def test_flat_allows_closure_when_stationary_and_curtains_disabled(self):
        self.mount.status = t.FLATTER
        self.roof.get_status.return_value = r.ROOF_OPENED
        self.curtain.get_status.return_value = c.CURTAIN_CLOSED
        close = roof(r.CLOSE)
        with self.assertRaises(Blocked):
            await self.devices.issue(close, self.devices.check)
        self.curtain.get_status.return_value = c.CURTAIN_DISABLED
        self.services["roof"].SetAction.return_value = r.RoofResponse(status=r.ROOF_CLOSING)
        await self.devices.issue(close, self.devices.check)
        self.assertFalse(await self.devices.confirmed(close))
        self.roof.get_status.return_value = r.ROOF_CLOSED
        self.assertTrue(await self.devices.confirmed(close))

    async def test_already_parked_or_parking_waits_without_reissuing(self):
        cmd = telescope(t.PARK_POSITION)
        self.mount.speed = t.SPEED_SLEWING
        await self.devices.issue(cmd, self.devices.check)
        self.assertFalse(await self.devices.confirmed(cmd))
        self.mount.speed = t.SPEED_NOT_TRACKING
        self.assertTrue(await self.devices.confirmed(cmd))
        await self.devices.issue(cmd, self.devices.check)
        self.assertTrue(await self.devices.confirmed(cmd))
        self.services["mount"].SetAction.assert_not_called()

    async def test_park_required_when_tracking(self):
        self.roof.get_status.return_value = r.ROOF_OPENED
        self.mount.status = t.EAST
        self.mount.speed = t.SPEED_TRACKING
        cmd = telescope(t.PARK_POSITION)
        await self.devices.issue(cmd, self.devices.check)
        self.services["mount"].SetAction.assert_awaited_once()
        self.assertFalse(await self.devices.confirmed(cmd))

    async def test_closed_or_closing_mirror_never_receives_another_close(self):
        cmd = mirror(m.CLOSE_COVER_MIRROR)
        for state in (m.COVER_MIRROR_CLOSING, m.COVER_MIRROR_CLOSED):
            self.mirror.get_status.return_value = state
            await self.devices.issue(cmd, self.devices.check)
            self.assertEqual(await self.devices.confirmed(cmd), state == m.COVER_MIRROR_CLOSED)
        self.mirror.close.assert_not_called()

    async def test_weather_prevents_open(self):
        self.devices.blocked = lambda: True
        with self.assertRaises(Blocked):
            await self.devices.issue(roof(r.OPEN), self.devices.check)
        self.services["roof"].SetAction.assert_not_called()


class IntegrationTests(IsolatedAsyncioTestCase):
    async def test_manual_writes_rejected_while_busy(self):
        from crac_server.scheduler.runtime import ManualService
        service = AsyncMock()
        engine = SimpleNamespace(busy=True)
        guard = ManualService(service, "mount", engine)
        context = AsyncMock()
        context.abort.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            await guard.SetAction(t.TelescopeRequest(action=t.PARK_POSITION), context)
        with self.assertRaises(RuntimeError):
            await guard.EqMove(None, context)
        service.SetAction.assert_not_called()
        service.EqMove.assert_not_called()
        await guard.SetAction(t.TelescopeRequest(action=t.CHECK_TELESCOPE), context)
        service.SetAction.assert_awaited_once()

    async def test_indigo_switch_is_explicit_and_current(self):
        from threading import Lock
        from crac_server.component.client.indigo import IndigoClient
        client = Mock(_socket_lock=Lock())
        client.seconds_since_last_message.return_value = 0
        prop = {"state": "Ok", "items": [
            {"name": "CONNECTED", "value": False},
            {"name": "DISCONNECTED", "value": True}]}
        client.get_property.return_value = prop
        self.assertIs(IndigoClient.connection_state(client, "Mount"), False)
        prop["state"] = "Busy"
        self.assertIsNone(IndigoClient.connection_state(client, "Mount"))
        prop["state"] = "Ok"
        client.seconds_since_last_message.return_value = 16
        self.assertIsNone(IndigoClient.connection_state(client, "Mount"))
        client._socket = None
        self.assertIsNone(IndigoClient.connection_state(client, "Mount"))
