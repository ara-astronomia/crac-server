from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from crac_protobuf import button_pb2 as b, cover_mirror_pb2 as m
from crac_protobuf import curtains_pb2 as c, roof_pb2 as r, telescope_pb2 as t
from crac_protobuf.scheduler_pb2 import Wait as W

from crac_server.scheduler.devices import Blocked, Observatory


def make_observatory(**overrides):
    mount = Mock()
    mount.polling = True
    mount.status = t.PARKED
    mount.speed = t.SPEED_NOT_TRACKING
    mount.movement_failed = False
    mount.aa_coords = Mock(alt=20.0, az=180.0)
    mount.seconds_since_last_reading = Mock(return_value=1.0)
    roof = Mock()
    roof.sensors_inconsistent = False
    roof.get_status = Mock(return_value=r.ROOF_OPENED)
    switches = {name: Mock() for name in
                ("TELE_SWITCH", "CCD_SWITCH", "FLAT_LIGHT", "DOME_LIGHT")}
    for sw in switches.values():
        sw.get_status = Mock(return_value=b.ON)
    switches["FLAT_LIGHT"].get_status = Mock(return_value=b.OFF)
    curtains = (Mock(), Mock())
    for side in curtains:
        side.get_status = Mock(return_value=c.CURTAIN_DISABLED)
    params = dict(
        mount=mount, roof=roof, mirror=Mock(), curtains=curtains, switches=switches,
        emergency=Mock(return_value=False), blocked=Mock(return_value=False),
        services={}, max_alt=30.0, max_age=5.0,
        connection=Mock(return_value=True), park_ready=Mock(return_value=True),
    )
    params.update(overrides)
    return Observatory(**params), params


class ConditionTests(IsolatedAsyncioTestCase):
    async def test_indigo_available_reflects_the_connection(self):
        obs, params = make_observatory()
        self.assertTrue(await obs.condition(W.INDIGO_AVAILABLE))
        self.assertFalse(await obs.condition(W.INDIGO_DISCONNECTED))
        params["connection"] = Mock(return_value=None)
        obs, _ = make_observatory(connection=params["connection"])
        self.assertIsNone(await obs.condition(W.INDIGO_AVAILABLE))

    async def test_roof_opened_and_closed(self):
        obs, params = make_observatory()
        self.assertTrue(await obs.condition(W.ROOF_OPENED))
        self.assertFalse(await obs.condition(W.ROOF_CLOSED))
        params["roof"].get_status = Mock(return_value=r.ROOF_CLOSED)
        self.assertTrue(await obs.condition(W.ROOF_CLOSED))
        params["roof"].get_status = Mock(return_value=r.ROOF_ERROR)
        self.assertIsNone(await obs.condition(W.ROOF_OPENED))

    async def test_roof_inconsistent_sensors_read_as_error(self):
        obs, params = make_observatory()
        params["roof"].sensors_inconsistent = True
        self.assertIsNone(await obs.condition(W.ROOF_OPENED))

    async def test_mirror_without_mirror_is_blocked(self):
        obs, _ = make_observatory(mirror=None)
        with self.assertRaises(Blocked):
            await obs.condition(W.MIRROR_OPENED)

    async def test_mirror_with_telescope_power_off_is_unknown(self):
        obs, params = make_observatory()
        params["switches"]["TELE_SWITCH"].get_status = Mock(return_value=b.OFF)
        self.assertIsNone(await obs.condition(W.MIRROR_OPENED))

    async def test_mirror_opened(self):
        obs, params = make_observatory()
        params["mirror"].get_status = Mock(return_value=m.COVER_MIRROR_OPENED)
        self.assertTrue(await obs.condition(W.MIRROR_OPENED))
        self.assertFalse(await obs.condition(W.MIRROR_CLOSED))

    async def test_curtains_down_only_when_both_disabled(self):
        obs, params = make_observatory()
        self.assertTrue(await obs.condition(W.CURTAINS_DOWN))
        params["curtains"][0].get_status = Mock(return_value=c.CURTAIN_OPENED)
        self.assertFalse(await obs.condition(W.CURTAINS_DOWN))
        params["curtains"][0].get_status = Mock(return_value=c.CURTAIN_ERROR)
        self.assertIsNone(await obs.condition(W.CURTAINS_DOWN))

    async def test_connected_requires_polling(self):
        obs, params = make_observatory()
        self.assertTrue(await obs.condition(W.CONNECTED))
        params["mount"].polling = False
        self.assertFalse(await obs.condition(W.CONNECTED))

    async def test_tracking_and_untracked(self):
        obs, params = make_observatory()
        params["mount"].speed = t.SPEED_TRACKING
        self.assertTrue(await obs.condition(W.TRACKING))
        self.assertFalse(await obs.condition(W.UNTRACKED))
        params["mount"].speed = t.SPEED_NOT_TRACKING
        self.assertTrue(await obs.condition(W.UNTRACKED))

    async def test_parked_needs_safe_position_and_park_ready(self):
        obs, params = make_observatory()
        self.assertTrue(await obs.condition(W.PARKED))
        params["park_ready"] = Mock(return_value=False)
        obs, _ = make_observatory(park_ready=params["park_ready"])
        self.assertFalse(await obs.condition(W.PARKED))

    async def test_stale_telemetry_is_unknown(self):
        obs, params = make_observatory()
        params["mount"].seconds_since_last_reading = Mock(return_value=99.0)
        self.assertIsNone(await obs.condition(W.TRACKING))

    async def test_unsupported_condition_is_blocked(self):
        obs, _ = make_observatory()
        with self.assertRaises(Blocked):
            await obs.condition(999)


class NativeSessionControlTests(IsolatedAsyncioTestCase):
    TASK_SOURCE = (
        "// @task Test\n"
        "var sequence = new Sequence(scheduler_task.name);\n"
        "sequence.wait(1);\n"
        "sequence.start();"
    )

    @staticmethod
    def vector(state="Ok", **items):
        return {"state": state, "items": [{"name": k, "value": v} for k, v in items.items()]}

    def make_session(self):
        from crac_protobuf.scheduler_pb2 import AinSequence, IndigoTask
        from crac_server.scheduler.native import (
            ADD, CURRENT, DEVICE, HOOKS, ROLES, START, TASKS, NativeSession)
        TASK_SOURCE, vector = self.TASK_SOURCE, self.vector

        vectors = {
            (DEVICE, START): vector("Busy"),
            (DEVICE, TASKS): vector(HEADER="h", **{"1": "x"}),
            (DEVICE, CURRENT): vector(STATE="RUNNING"),
            (DEVICE, HOOKS): vector(),
            (DEVICE, ROLES): vector(SCRIPTING="Scripting Agent", IMAGER="Imager Agent"),
            (DEVICE, ADD): vector("Ok"),
        }

        def send(message):
            body = message.get("newTextVector") or message.get("newSwitchVector") or {}
            if body.get("name") == "AGENT_ABORT_PROCESS":
                vectors[DEVICE, START] = vector("Ok")
            if body.get("name") == "AGENT_PAUSE_PROCESS":
                vectors[DEVICE, "AGENT_PAUSE_PROCESS"] = vector(
                    PAUSE_WAIT=body["items"][0]["value"])
            return True

        agents = Mock()
        agents.names = {}
        agents.mount_name = "Mount"
        agents.client.send = Mock(side_effect=send)
        agents.get = Mock(side_effect=lambda d, n: vectors.get((d, n)))

        async def refresh(pairs, timeout=1.5):
            return {pair: vectors[pair] for pair in pairs if pair in vectors}

        agents.refresh = AsyncMock(side_effect=refresh)
        item = AinSequence(filename="queue", tasks=[
            IndigoTask(filename="a.task", source=TASK_SOURCE)])
        session = NativeSession(agents, item)
        session.sent = True
        session.started = True
        session.ids = {"1"}
        return session, agents

    async def test_abort_is_confirmed(self):
        from unittest.mock import patch
        session, agents = self.make_session()
        with patch("asyncio.sleep", new=AsyncMock()):
            await session.control(abort=True)
        calls = [str(m) for m in agents.client.send.call_args_list]
        self.assertTrue(any("AGENT_ABORT_PROCESS" in m for m in calls))

    async def test_pause_is_confirmed(self):
        from unittest.mock import patch
        session, agents = self.make_session()
        with patch("asyncio.sleep", new=AsyncMock()):
            await session.control(pause=True)
        self.assertTrue(session.paused)

    async def test_control_on_unststarted_session_does_nothing(self):
        session, agents = self.make_session()
        session.sent = False
        await session.control(abort=True)
        agents.client.send.assert_not_called()
