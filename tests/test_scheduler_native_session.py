from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from crac_protobuf.scheduler_pb2 import AinSequence, IndigoTask

from crac_server.scheduler.native import (
    ADD, CURRENT, DEVICE, HOOKS, ROLES, START, TASKS, NativeSession,
)
from crac_server.scheduler.ain import AGENT, RUN
from crac_server.scheduler.ain import STATE as AIN_STATE

TASK_SOURCE = (
    "// @task Test\n"
    "var sequence = new Sequence(scheduler_task.name);\n"
    "sequence.wait(1);\n"
    "sequence.start();"
)


def vector(state="Ok", **items):
    return {"state": state, "items": [{"name": k, "value": v} for k, v in items.items()]}


class NativeSessionStartTests(IsolatedAsyncioTestCase):
    """Happy path of the native INDIGO Scheduler queue: empty queue check,
    task upload, confirmation and start."""

    async def test_start_uploads_the_task_and_starts_the_queue(self):
        vectors = {}

        def send(message):
            body = message.get("newTextVector") or message.get("newSwitchVector") or {}
            if body.get("name") == ADD:
                script = body["items"][0]["value"]
                vectors[DEVICE, TASKS] = vector(HEADER="h", **{"1": "x"})
                vectors[DEVICE, "AGENT_SCHEDULER_TASK_1"] = vector(TASK=script)
            return True

        agents = Mock()
        agents.names = {}
        agents.mount_name = "Mount"
        agents.client.send = Mock(side_effect=send)
        agents.get = Mock(side_effect=lambda d, n: vectors.get((d, n)))

        async def refresh(pairs, timeout=1.5):
            return {pair: vectors[pair] for pair in pairs if pair in vectors}

        agents.refresh = AsyncMock(side_effect=refresh)

        vectors[DEVICE, START] = vector("Ok")
        vectors[DEVICE, CURRENT] = vector(STATE="IDLE")
        vectors[DEVICE, HOOKS] = vector()
        vectors[DEVICE, ROLES] = vector(SCRIPTING="Scripting Agent", IMAGER="Imager Agent")
        vectors[DEVICE, TASKS] = vector(HEADER="h")
        vectors[DEVICE, ADD] = vector("Ok")
        vectors[AGENT, RUN] = vector("Idle")
        vectors[AGENT, AIN_STATE] = vector("Idle")
        vectors["Imager Agent", "AGENT_START_PROCESS"] = vector("Ok")
        vectors["Imager Agent", "FILTER_CCD_LIST"] = vector("Ok", CCD=True)

        item = AinSequence(filename="queue", tasks=[
            IndigoTask(filename="a.task", source=TASK_SOURCE)])
        session = NativeSession(agents, item)
        with patch("asyncio.sleep", new=AsyncMock()):
            await session.start(AsyncMock())

        self.assertTrue(session.sent)
        self.assertTrue(session.started)
        self.assertEqual(session.ids, {"1"})
        calls = [str(m) for m in agents.client.send.call_args_list]
        self.assertTrue(any(ADD in m for m in calls))
        self.assertTrue(any("newSwitchVector" in m and "START" in m for m in calls))
