import os
from functools import lru_cache

from crac_server.component.cover_mirror.cover_mirror_control import CoverMirrorControl


@lru_cache(maxsize=1)
def cover_mirror() -> CoverMirrorControl:
    return CoverMirrorControl()


def mock_without_mirror():
    from crac_server.config import Config
    driver = Config.getValue("driver", "telescope")
    return (
        os.getenv("CRAC_MOCK_WITHOUT_MIRROR") == "on"
        and driver == "simulator" and Config.getBoolean("gpio_mock", "server")
        and os.getenv("GPIOZERO_PIN_FACTORY") == "mock"
        and Config.getValue("loopback_ip", "server") == "127.0.0.1"
    )
