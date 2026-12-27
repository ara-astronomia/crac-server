"""Scheduler gRPC boundary."""

import grpc
from crac_protobuf.scheduler_pb2_grpc import SchedulerServicer

from crac_server.scheduler.engine import Blocked, InvalidPlan


class SchedulerService(SchedulerServicer):
    def __init__(self, engine):
        self.engine = engine

    async def Validate(self, request, context):
        return self.engine.validate(request)

    async def GetDevices(self, request, context):
        catalog = await self.engine.agents.catalog()
        catalog.running = self.engine.busy
        return catalog

    async def SaveDevices(self, request, context):
        try:
            return await self.engine.agents.save(request, self.engine)
        except InvalidPlan as exc:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        except Blocked as exc:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
        except OSError:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION,
                                "Impossibile scrivere dispositivi.ini")

    async def Current(self, request, context):
        return self.engine.dashboard()

    async def Start(self, request, context):
        try:
            return self.engine.start(request)
        except InvalidPlan as exc:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        except Blocked as exc:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))

    async def Control(self, request, context):
        try:
            return self.engine.control(request)
        except Blocked as exc:
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, str(exc))
