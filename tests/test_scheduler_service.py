import grpc
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from crac_protobuf.scheduler_pb2 import (
    ControlRequest, CurrentRequest, DeviceCatalog, DeviceSelection, Run,
)

from crac_server.scheduler.engine import Blocked, InvalidPlan
from crac_server.service.scheduler_service import SchedulerService


class ServicerErrorMappingTests(IsolatedAsyncioTestCase):
    """Every abort branch of the scheduler servicer, with the gRPC status
    code the cloud router maps on."""

    def setUp(self):
        self.engine = Mock()
        self.engine.busy = False
        self.service = SchedulerService(self.engine)
        self.context = AsyncMock()

    async def test_save_devices_invalid_selection_is_invalid_argument(self):
        self.engine.agents.save = AsyncMock(side_effect=InvalidPlan("Invalid device name"))
        await self.service.SaveDevices(DeviceSelection(), self.context)
        self.context.abort.assert_awaited_once_with(
            grpc.StatusCode.INVALID_ARGUMENT, "Invalid device name")

    async def test_save_devices_blocked_is_failed_precondition(self):
        self.engine.agents.save = AsyncMock(side_effect=Blocked("Sequence active"))
        await self.service.SaveDevices(DeviceSelection(), self.context)
        self.context.abort.assert_awaited_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, "Sequence active")

    async def test_save_devices_write_error_is_failed_precondition(self):
        self.engine.agents.save = AsyncMock(side_effect=OSError("disk full"))
        await self.service.SaveDevices(DeviceSelection(), self.context)
        self.context.abort.assert_awaited_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, "Impossibile scrivere dispositivi.ini")

    async def test_save_devices_returns_the_catalog(self):
        catalog = DeviceCatalog(online=True, revision="r1")
        self.engine.agents.save = AsyncMock(return_value=catalog)
        result = await self.service.SaveDevices(DeviceSelection(), self.context)
        self.assertIs(result, catalog)
        self.context.abort.assert_not_awaited()

    async def test_start_invalid_plan_is_invalid_argument(self):
        self.engine.start = Mock(side_effect=InvalidPlan("Unknown command"))
        await self.service.Start(Mock(), self.context)
        self.context.abort.assert_awaited_once_with(
            grpc.StatusCode.INVALID_ARGUMENT, "Unknown command")

    async def test_start_blocked_is_failed_precondition(self):
        self.engine.start = Mock(side_effect=Blocked("Sequence already active or stopping"))
        await self.service.Start(Mock(), self.context)
        self.context.abort.assert_awaited_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, "Sequence already active or stopping")

    async def test_control_blocked_is_failed_precondition(self):
        self.engine.control = Mock(side_effect=Blocked("Sequenza non attiva"))
        await self.service.Control(ControlRequest(run_id="x"), self.context)
        self.context.abort.assert_awaited_once_with(
            grpc.StatusCode.FAILED_PRECONDITION, "Sequenza non attiva")

    async def test_control_returns_the_run(self):
        run = Run(run_id="x", state=Run.PAUSED)
        self.engine.control = Mock(return_value=run)
        result = await self.service.Control(ControlRequest(run_id="x"), self.context)
        self.assertIs(result, run)


class GetDevicesTests(IsolatedAsyncioTestCase):
    async def test_catalog_reports_the_engine_busy_flag(self):
        engine = Mock()
        engine.busy = True
        engine.agents.catalog = AsyncMock(return_value=DeviceCatalog(online=True))
        service = SchedulerService(engine)
        result = await service.GetDevices(CurrentRequest(), AsyncMock())
        self.assertTrue(result.running)
        self.assertTrue(result.online)

    async def test_catalog_when_idle(self):
        engine = Mock()
        engine.busy = False
        engine.agents.catalog = AsyncMock(return_value=DeviceCatalog(online=False))
        service = SchedulerService(engine)
        result = await service.GetDevices(CurrentRequest(), AsyncMock())
        self.assertFalse(result.running)
        self.assertFalse(result.online)


class CurrentTests(IsolatedAsyncioTestCase):
    async def test_current_returns_the_dashboard(self):
        engine = Mock()
        run = Run(run_id="r1", state=Run.RUNNING, step_number=2)
        engine.dashboard = Mock(return_value=run)
        service = SchedulerService(engine)
        result = await service.Current(CurrentRequest(), AsyncMock())
        self.assertIs(result, run)
        engine.dashboard.assert_called_once()
