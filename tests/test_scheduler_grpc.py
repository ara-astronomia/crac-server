import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

import grpc
from crac_protobuf import scheduler_pb2 as pb
from crac_protobuf import scheduler_pb2_grpc as pbg
from crac_protobuf.scheduler_pb2 import Wait as W

from crac_server.scheduler.engine import Engine
from crac_server.service.scheduler_service import SchedulerService


class GrpcTransportTests(unittest.IsolatedAsyncioTestCase):
    """Real aio server and stub on a socket: the generated clients, the
    status codes and the user-facing messages must survive the transport."""

    async def asyncSetUp(self):
        self.devices = Mock()
        self.devices.quick_action.return_value = (
            pb.QUICK_NONE, 'Controlla alimentatori, connessione e posizione del telescopio')
        self.devices.issue = AsyncMock()
        self.devices.confirmed = AsyncMock(return_value=True)
        self.devices.condition = AsyncMock(return_value=True)
        self.engine = Engine(self.devices, interval=0.01)
        self.server = grpc.aio.server()
        pbg.add_SchedulerServicer_to_server(SchedulerService(self.engine), self.server)
        port = self.server.add_insecure_port('localhost:0')
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f'localhost:{port}')
        self.stub = pbg.SchedulerStub(self.channel)
        self.plan = pb.Plan(name='Prova', steps=[pb.Step(wait=W(delay_seconds=1))])

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(None)
        await self.engine.close()

    async def test_validate_accepts_a_valid_plan(self):
        result = await self.stub.Validate(self.plan)
        self.assertTrue(result.valid)
        self.assertEqual(list(result.errors), [])

    async def test_validate_reports_errors_in_italian(self):
        bad = pb.Plan(name='Bad', steps=[pb.Step(wait=W(condition=W.PARKED))])
        result = await self.stub.Validate(bad)
        self.assertFalse(result.valid)
        self.assertTrue(any('Timeout obbligatorio' in e for e in result.errors),
                        list(result.errors))

    async def test_start_current_and_completion_over_the_wire(self):
        run = await self.stub.Start(pb.StartRequest(request_id='grpc-1', plan=self.plan))
        self.assertEqual(run.state, pb.Run.RUNNING)
        current = await self.stub.Current(pb.CurrentRequest())
        self.assertEqual(current.run_id, run.run_id)
        await asyncio.sleep(1.5)
        done = await self.stub.Current(pb.CurrentRequest())
        self.assertEqual(done.state, pb.Run.COMPLETED)
        self.assertEqual(done.detail, 'Sequenza completata')

    async def test_start_is_idempotent_on_the_same_request_id(self):
        request = pb.StartRequest(request_id='grpc-2', plan=self.plan)
        first = await self.stub.Start(request)
        second = await self.stub.Start(request)
        self.assertEqual(second.run_id, first.run_id)

    async def test_denied_quick_action_returns_failed_precondition_in_italian(self):
        request = pb.StartRequest(request_id='grpc-3', plan=self.plan,
                                  quick_action=pb.QUICK_CLOSE)
        with self.assertRaises(grpc.RpcError) as ctx:
            await self.stub.Start(request)
        self.assertEqual(ctx.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn('Comando non disponibile', ctx.exception.details())

    async def test_control_on_unknown_run_returns_failed_precondition_in_italian(self):
        request = pb.ControlRequest(run_id='inesistente', action=pb.ControlRequest.STOP)
        with self.assertRaises(grpc.RpcError) as ctx:
            await self.stub.Control(request)
        self.assertEqual(ctx.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertIn('Sequenza non attiva', ctx.exception.details())


if __name__ == '__main__':
    unittest.main()
