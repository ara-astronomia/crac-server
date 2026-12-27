import logging
import logging.config
import os
from dotenv import load_dotenv
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_CONF_PATH = os.path.join(BASE_DIR, 'logging.conf')
load_dotenv()
logging.config.fileConfig(LOG_CONF_PATH, disable_existing_loggers=False)
logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO"))

# The emergency closure parks the telescope, and the park converts
# alt/az to RA: a catalog without fresh measures must not stop it.
# IERS_AUTO_DOWNLOAD=false is for deployments that know they have no
# network, so the doomed download attempts never slow the park down.
from astropy.utils.iers import conf as iers_conf
iers_conf.auto_max_age = None
if os.environ.get("IERS_AUTO_DOWNLOAD", "").lower() in ("false", "0", "no"):
    iers_conf.auto_download = False

from crac_protobuf.chart_pb2_grpc import add_WeatherServicer_to_server
from crac_protobuf.telescope_pb2_grpc import add_TelescopeServicer_to_server
from crac_protobuf.roof_pb2_grpc import add_RoofServicer_to_server
from crac_protobuf.curtains_pb2_grpc import add_CurtainServicer_to_server
from crac_protobuf.button_pb2_grpc import add_ButtonServicer_to_server
from crac_protobuf.cover_mirror_pb2_grpc import add_CoverMirrorServicer_to_server
from crac_protobuf.data_image_pb2_grpc import add_ImageConfigServiceServicer_to_server
from crac_protobuf.geographic_pb2_grpc import add_GeographicServiceServicer_to_server
from crac_protobuf.ups_pb2_grpc import add_UpsServicer_to_server
from crac_server.service.weather_service import WeatherService
from crac_server.service.telescope_service import TelescopeService
from crac_server.service.roof_service import RoofService
from crac_server.service.curtains_service import CurtainsService
from crac_server.service.button_service import ButtonService
from crac_server.service.cover_mirror_service import CoverMirrorService
from crac_server.service.geographic_service import GeographicServicer
from crac_server.service.image_config_service import ImageConfigServicer
from crac_server.service.ups_service import ups_service
from crac_server.service.emergency_closure import emergency_closure
from crac_server.component.button_control import switches
from crac_server.component.cover_mirror import cover_mirror, mock_without_mirror
from crac_server.component.curtains.factory_curtain import curtain_east, curtain_west
from crac_server.component.roof import roof
from crac_server.component.telescope import telescope
from crac_server.component.ups import ups
from crac_server.component.weather import weather
from crac_server.config import Config, config_path
import asyncio
import grpc
from gpiozero import Device


logger = logging.getLogger('crac_server.app')


def build_components():
    """
    Build every component up front, so that hardware or configuration missing
    shows up while starting instead of on the first request that needs it.
    """
    logger.info(f'Configuration: {config_path()}')
    Device.ensure_pin_factory()
    logger.info(f'GPIO pin factory: {type(Device.pin_factory).__name__}')
    for build in (roof, curtain_east, curtain_west, telescope, weather, switches, cover_mirror, ups, emergency_closure):
        if build is cover_mirror and mock_without_mirror():
            logger.info("Local simulation: mirror cover excluded")
            continue
        build()


async def serve():
    build_components()
    server = grpc.aio.server()
    services = {
        "button": ButtonService(), "curtains": CurtainsService(),
        "roof": RoofService(), "mount": TelescopeService(),
        "mirror": CoverMirrorService(),
    }
    scheduler = None
    if os.getenv("CRAC_SCHEDULER_ENABLED", "").lower() in ("1", "on", "true"):
        from crac_server.scheduler.runtime import register
        scheduler, services = register(server, services)
    add_ButtonServicer_to_server(services["button"], server)
    add_CurtainServicer_to_server(services["curtains"], server)
    add_RoofServicer_to_server(services["roof"], server)
    add_TelescopeServicer_to_server(services["mount"], server)
    weather_service = WeatherService()
    add_WeatherServicer_to_server(
        weather_service, server
    )
    add_CoverMirrorServicer_to_server(
        services["mirror"], server
    )
    ups_instance = ups_service()
    add_UpsServicer_to_server(
        ups_instance, server
    )
    add_GeographicServiceServicer_to_server(
        GeographicServicer(), server
    )
    add_ImageConfigServiceServicer_to_server(
        ImageConfigServicer(), server
    )
    server.add_insecure_port(
        f'{Config.getValue("loopback_ip", "server")}:{Config.getValue("port", "server")}')
    logger.info(f'Server loaded on port {Config.getValue("port", "server")}')
    await server.start()
    weather_watch = asyncio.create_task(weather_service.watch())
    ups_watch = asyncio.create_task(ups_instance.watch())
    try:
        await server.wait_for_termination()
    finally:
        if scheduler:
            await scheduler.close()
        weather_watch.cancel()
        ups_watch.cancel()


def main():
    """A crash must not run gpiozero's atexit cleanup: it releases every
    GPIO pin, which on this hardware drives the roof and the switches."""
    try:
        asyncio.run(serve())
    except BaseException:
        logger.exception('crac-server crashed')
        os._exit(1)


if __name__ == "__main__":
    main()