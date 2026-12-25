from configparser import ConfigParser
from crac_protobuf.telescope_pb2 import (
    AltazimutalCoords,
    TelescopeSpeed,
    TelescopeStatus,
)
from crac_server import config
from crac_server.component.telescope.telescope import Telescope as TelescopeBase, TelescopeReading
from crac_server.config import Config
from datetime import datetime, UTC
import logging
import os


logger = logging.getLogger(__name__)

INI_PATH = os.path.join(os.path.dirname(__file__), "telescope.ini")


class Telescope(TelescopeBase):
    def __init__(self):
        super().__init__()
    
    def set_speed(self, speed: TelescopeSpeed):
        if speed == TelescopeSpeed.SPEED_TRACKING:
            sl = 1
            tr = 0
        elif speed == TelescopeSpeed.SPEED_SLEWING:
            sl = 0
            tr = 1
        else:
            sl = 1
            tr = 1
        aa_coords = self._retrieve_aa_coords()
        telescope_config = ConfigParser()
        telescope_config["coords"] = {'alt': str(aa_coords.alt), 'az': str(aa_coords.az), 'tr': str(tr), 'sl': str(sl), 'error': 0}
        with open(INI_PATH, 'w') as telescope_file:
            telescope_config.write(telescope_file)

    def park(self, speed: TelescopeSpeed):
        self._move(
            aa_coords=AltazimutalCoords(
                alt=config.Config.getFloat("park_alt", "telescope"),
                az=config.Config.getFloat("park_az", "telescope")
            ),
            speed=speed
        )

    def flat(self, speed: TelescopeSpeed):
        self._move(
            aa_coords=AltazimutalCoords(
                alt=config.Config.getFloat("flat_alt", "telescope"),
                az=config.Config.getFloat("flat_az", "telescope")
            ),
            speed=speed
        )

    def retrieve(self) -> TelescopeReading:
        aa_coords = self._retrieve_aa_coords()
        eq_coords = self._altaz2radec(aa_coords, decimal_places=2, obstime=datetime.now(UTC))
        speed = self._retrieve_speed()
        status = self._retrieve_status(aa_coords)

        return TelescopeReading(eq_coords, aa_coords, speed, status)

    def _move(self, aa_coords: AltazimutalCoords, speed: TelescopeSpeed):
        if speed == TelescopeSpeed.SPEED_TRACKING:
            sl = 1
            tr = 0
        elif speed == TelescopeSpeed.SPEED_SLEWING:
            sl = 0
            tr = 1
        else:
            sl = 1
            tr = 1
        telescope_config = ConfigParser()
        telescope_config["coords"] = {'alt': str(aa_coords.alt), 'az': str(aa_coords.az), 'tr': str(tr), 'sl': str(sl), 'error': 0}
        with open(INI_PATH, 'w') as telescope_file:
            telescope_config.write(telescope_file)

    def _retrieve_status(self, aa_coords):
        """Resolve overlapping park and flat tolerances at the exact flat target."""
        if (self.polling and aa_coords == self._flat_coordinate and
                (aa_coords.alt, aa_coords.az) != (Config.getFloat("park_alt", "telescope"),
                                                 Config.getFloat("park_az", "telescope"))):
            return TelescopeStatus.FLATTER
        return super()._retrieve_status(aa_coords)

    def _retrieve_aa_coords(self) -> AltazimutalCoords:
        telescope_config = ConfigParser()
        telescope_config.read(INI_PATH)
        alt = telescope_config.get("coords", "alt", fallback=0)
        az = telescope_config.get("coords", "az", fallback=0)
        return AltazimutalCoords(alt=float(alt), az=float(az))

    def _retrieve_speed(self) -> TelescopeSpeed:
        telescope_config = ConfigParser()
        telescope_config.read(INI_PATH)
        tr = telescope_config.get("coords", "tr", fallback="1")
        sl = telescope_config.get("coords", "sl", fallback="1")
        if tr == "1" and sl == "1":
            return TelescopeSpeed.SPEED_NOT_TRACKING
        elif tr == "0" and sl == "1":
            return TelescopeSpeed.SPEED_TRACKING
        elif tr == "1" and sl == "0":
            return TelescopeSpeed.SPEED_SLEWING
        return TelescopeSpeed.SPEED_ERROR
