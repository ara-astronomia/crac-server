import asyncio
import logging
from crac_server.component.cover_mirror import mock_without_mirror
from crac_protobuf.button_pb2 import ButtonGui, KEY_COVER_MIRROR, LABEL_DISABLE
from crac_protobuf.cover_mirror_pb2 import (
    CoverMirrorAction,
    CoverMirrorRequest,  # type: ignore
    CoverMirrorResponse,  # type: ignore
)
from crac_protobuf.cover_mirror_pb2_grpc import CoverMirrorServicer  # type: ignore
from crac_server.converter.cover_mirror_converter import CoverMirrorMediator
from crac_server.handler.cover_mirror_handler import (
    CoverMirrorHandler,
    CoverMirrorSwitchHandler,
)

logger = logging.getLogger(__name__)


class CoverMirrorService(CoverMirrorServicer):
    async def SetAction(self, request: CoverMirrorRequest, context) -> CoverMirrorResponse:
        logger.debug("Request " + str(request))
        if mock_without_mirror():
            return CoverMirrorResponse(button_gui=ButtonGui(
                key=KEY_COVER_MIRROR, label=LABEL_DISABLE, is_disabled=True))
        # A dashboard poll must not hold up the scheduler or other RPCs.
        if request.action == CoverMirrorAction.CHECK_COVER_MIRROR:
            cover_mirror_mediator = await asyncio.to_thread(CoverMirrorMediator, request)
        else:
            cover_mirror_mediator = CoverMirrorMediator(request)
        switch_handler = CoverMirrorSwitchHandler()
        switch_handler.set_next(CoverMirrorHandler())
        return switch_handler.handle(cover_mirror_mediator)
