import asyncio
import logging

from crac_protobuf.button_pb2 import ButtonGui, KEY_COVER_MIRROR, LABEL_DISABLE
from crac_protobuf.cover_mirror_pb2 import (
    CoverMirrorRequest,  # type: ignore
    CoverMirrorResponse,  # type: ignore
)
from crac_protobuf.cover_mirror_pb2_grpc import CoverMirrorServicer  # type: ignore

from crac_server.component.cover_mirror import mock_without_mirror
from crac_server.converter.cover_mirror_converter import CoverMirrorMediator
from crac_server.handler.cover_mirror_handler import (
    CoverMirrorHandler,
    CoverMirrorSwitchHandler,
)

logger = logging.getLogger(__name__)


class CoverMirrorService(CoverMirrorServicer):
    async def SetAction(self, request: CoverMirrorRequest, context) -> CoverMirrorResponse:
        """The mediator reads the device status over INDIGO, so it is built
        off the event loop for every action, not only for dashboard polls.
        The handler chain stays on the loop: it spawns the movement tasks."""
        logger.debug("Request " + str(request))
        if mock_without_mirror():
            return CoverMirrorResponse(button_gui=ButtonGui(
                key=KEY_COVER_MIRROR, label=LABEL_DISABLE, is_disabled=True))
        cover_mirror_mediator = await asyncio.to_thread(CoverMirrorMediator, request)
        switch_handler = CoverMirrorSwitchHandler()
        switch_handler.set_next(CoverMirrorHandler())
        return switch_handler.handle(cover_mirror_mediator)
