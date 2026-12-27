"""Bind the engine to the same components used by the manual controls."""

from pathlib import Path

import grpc
from crac_protobuf import button_pb2 as b, cover_mirror_pb2 as m
from crac_protobuf import curtains_pb2 as c, roof_pb2 as r, telescope_pb2 as t
from crac_protobuf.emergency_closure_pb2 import EMERGENCY_CLOSURE_STATUS_IDLE
from crac_protobuf.scheduler_pb2_grpc import add_SchedulerServicer_to_server

from crac_server.scheduler.agents import AgentDevices
from crac_server.scheduler.devices import Observatory
from crac_server.scheduler.engine import Engine
from crac_server.service.scheduler_service import SchedulerService


READ_ACTIONS = {
    "button": b.CHECK_BUTTON, "curtains": c.CHECK_CURTAIN,
    "mount": t.CHECK_TELESCOPE, "roof": r.CHECK_ROOF,
    "mirror": m.CHECK_COVER_MIRROR,
}


class ManualService:
    """Keep polls and other RPCs available, serialize manual writes with runs."""

    def __init__(self, service, key, engine):
        self.service = service
        self.key = key
        self.engine = engine

    def __getattr__(self, name):
        method = getattr(self.service, name)
        if name not in ("Move", "EqMove", "AAMove"):
            return method

        async def guarded(request, context):
            if self.engine.busy:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION,
                                    "Prima ferma lo Scheduler")
            return await method(request, context)

        return guarded

    async def SetAction(self, request, context):
        if self.engine.busy:
            if request.action not in (0, READ_ACTIONS[self.key]):
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION,
                                    "Prima ferma lo Scheduler")
            if self.key == "mount":
                request.autolight = False
        return await self.service.SetAction(request, context)


def register(server, services):
    from crac_server.component.button_control import switches
    from crac_server.component.client.indigo import get_indigo_client
    from crac_server.component.cover_mirror import cover_mirror, mock_without_mirror
    from crac_server.component.curtains.factory_curtain import curtain_east, curtain_west
    from crac_server.component.roof import roof
    from crac_server.component.telescope import telescope
    from crac_server.config import Config, config_path
    from crac_server.service.emergency_closure import emergency_closure
    from crac_server.service.external_conditions import external_conditions

    mount = telescope()
    emergency = emergency_closure()
    driver = Config.getValue("driver", "telescope")
    client = get_indigo_client(Config.getValue("hostname", "telescope"),
                               Config.getInt("port", "telescope"))
    name = Config.getValue("name", "indigo")
    omit_mirror = mock_without_mirror()
    agents = AgentDevices(client, Path(config_path()).with_name("dispositivi.ini"), name,
                          mock_without_mirror=omit_mirror)
    if driver == "indigo":

        def connection():
            return client.connection_state(name)

        def park_ready():
            prop = client.get_property(name, "MOUNT_PARK", timeout=0)
            return bool(prop and prop.get("state") == "Ok" and any(
                item.get("name") == "PARKED" and item.get("value") is True
                for item in prop.get("items", [])))
    else:
        def connection():
            if driver == "simulator" and switches()["TELE_SWITCH"].get_status() == b.ON:
                return True
            return None

        def park_ready():
            return driver == "simulator"

    devices = Observatory(
        mount=mount, roof=roof(), mirror=None if omit_mirror else cover_mirror(),
        curtains=(curtain_east(), curtain_west()), switches=switches(),
        emergency=lambda: emergency.state().status != EMERGENCY_CLOSURE_STATUS_IDLE,
        blocked=external_conditions().operation_blocked, services=services,
        max_alt=Config.getFloat("max_secure_alt", "telescope"),
        max_age=min(5, emergency.max_reading_age),
        connection=connection, park_ready=park_ready)
    engine = Engine(devices, agents=agents,
                    history_path=Path(config_path()).with_name("scheduler_history.json"))
    emergency.on_critical = lambda: engine.stop("Emergency closure")
    add_SchedulerServicer_to_server(SchedulerService(engine), server)
    return engine, {key: ManualService(service, key, engine)
                    for key, service in services.items()}
