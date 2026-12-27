"""Observatory commands and positive completion checks."""

import asyncio
from time import monotonic

from crac_protobuf import scheduler_pb2 as pb
from crac_protobuf import button_pb2 as b, cover_mirror_pb2 as m
from crac_protobuf import curtains_pb2 as c, roof_pb2 as r, telescope_pb2 as t
from crac_protobuf.scheduler_pb2 import Wait as W

from crac_server.scheduler.engine import Blocked


def _is_opening(command):
    target = command.WhichOneof("target")
    if target == "roof":
        return command.roof.action == r.OPEN
    if target == "curtains":
        return command.curtains.action == c.ENABLE
    if target == "cover_mirror":
        return command.cover_mirror.action == m.OPEN_COVER_MIRROR
    return False


def _is_shutdown(command):
    target = command.WhichOneof("target")
    if target == "telescope":
        return command.telescope.action == t.TELESCOPE_DISCONNECT
    if target == "button":
        request = command.button
        return (request.type in (b.TELE_SWITCH, b.CCD_SWITCH)
                and request.action == b.TURN_OFF)
    return False


def require(ok, message):
    if not ok:
        raise Blocked(message)


class Observatory:
    def __init__(self, *, mount, roof, mirror, curtains, switches, emergency,
                 blocked, services, max_alt, max_age, connection, park_ready):
        self.mount = mount
        self.roof = roof
        self.mirror = mirror
        self.curtains = curtains
        self.switches = switches
        self.emergency = emergency
        self.blocked = blocked
        self.services = services
        self.max_alt = max_alt
        self.max_age = max_age
        self.connection = connection
        self.park_ready = park_ready
        self.light = False
        self.sent_at = 0

    def check(self):
        require(not self.emergency(), "Chiusura d'emergenza attiva")

    def quick_action(self):
        """Offer at most one shortcut based on current physical state."""
        if self.emergency():
            return pb.QUICK_NONE, "Chiusura d'emergenza attiva"
        roof = self._roof()
        if roof not in (r.ROOF_OPENED, r.ROOF_CLOSED):
            return pb.QUICK_NONE, "Tetto in movimento o stato incerto"
        if self.switches["FLAT_LIGHT"].get_status() != b.OFF:
            return pb.QUICK_NONE, "Controlla che il pannello Flat sia spento"
        if roof == r.ROOF_CLOSED and not self.mount.polling:
            if not all(self.switches[k].get_status() == b.OFF for k in ("TELE_SWITCH", "CCD_SWITCH")):
                return pb.QUICK_NONE, ("Alimentatori ancora accesi · spegnili "
                                       "dal pannello per riabilitare l'apertura")
            if self.blocked():
                return pb.QUICK_NONE, "Meteo o UPS non permettono l'apertura"
            return pb.QUICK_OPEN, "Osservatorio chiuso"
        if self._readable() and self.mount.speed in (t.SPEED_TRACKING, t.SPEED_NOT_TRACKING):
            if roof == r.ROOF_OPENED:
                return pb.QUICK_CLOSE, "Tetto aperto"
            if self.mount.status in (t.FLATTER, t.PARKED) and self.mount.aa_coords.alt <= self.max_alt:
                return pb.QUICK_CLOSE, "Tetto chiuso · completa lo spegnimento"
        return pb.QUICK_NONE, "Controlla alimentatori, connessione e posizione del telescopio"

    def _roof(self):
        return r.ROOF_ERROR if self.roof.sensors_inconsistent else self.roof.get_status()

    def _curtains(self):
        return tuple(side.get_status() for side in self.curtains)

    def _on(self, name):
        return self.switches[name].get_status() == b.ON

    def _readable(self):
        mount = self.mount
        coords = mount.aa_coords
        return (mount.polling and self._on("TELE_SWITCH")
                and mount.seconds_since_last_reading() <= self.max_age
                and t.PARKED <= mount.status < t.LOST
                and coords is not None and -90 <= coords.alt <= 90
                and 0 <= coords.az <= 360)

    def _safe(self):
        return (self._readable() and self.mount.aa_coords.alt <= self.max_alt
                and self.mount.speed == t.SPEED_NOT_TRACKING
                and not self.mount.movement_failed)

    async def condition(self, kind):
        if kind in (W.INDIGO_AVAILABLE, W.INDIGO_DISCONNECTED):
            connected = await asyncio.to_thread(self.connection)
            if connected is None:
                return None
            return connected if kind == W.INDIGO_AVAILABLE else not connected
        if kind in (W.ROOF_OPENED, W.ROOF_CLOSED):
            status = self._roof()
            if status not in (r.ROOF_OPENED, r.ROOF_CLOSED, r.ROOF_OPENING, r.ROOF_CLOSING):
                return None
            return status == (r.ROOF_OPENED if kind == W.ROOF_OPENED else r.ROOF_CLOSED)
        if kind in (W.MIRROR_OPENED, W.MIRROR_CLOSED):
            require(self.mirror is not None, "Specchio escluso dalla prova. Ricrea la macro.")
            if not self._on("TELE_SWITCH"):
                return None
            status = await asyncio.to_thread(self.mirror.get_status)
            if status in (m.COVER_MIRROR_ERROR, m.COVER_MIRROR_DEFAULT_STATUS):
                return None
            return status == (m.COVER_MIRROR_OPENED if kind == W.MIRROR_OPENED
                              else m.COVER_MIRROR_CLOSED)
        if kind == W.CURTAINS_DOWN:
            sides = self._curtains()
            if any(s in (c.CURTAIN_ERROR, c.CURTAIN_DANGER, 0) for s in sides):
                return None
            return all(s in (c.CURTAIN_DISABLED, c.CURTAIN_CLOSED) for s in sides)
        mount = self.mount
        if kind == W.CONNECTED and not mount.polling:
            return False
        if not self._readable():
            return None
        if kind == W.CONNECTED:
            return True
        if mount.speed == t.SPEED_ERROR or mount.movement_failed:
            return None
        if kind == W.PARKED:
            return mount.status == t.PARKED and self._safe() and self.park_ready()
        if kind == W.FLAT_POSITION:
            return mount.status == t.FLATTER and mount.speed in (
                t.SPEED_TRACKING, t.SPEED_NOT_TRACKING)
        if kind == W.SAFE_POSITION:
            return self._safe()
        if kind == W.TRACKING:
            return mount.speed == t.SPEED_TRACKING
        if kind == W.UNTRACKED:
            return mount.speed == t.SPEED_NOT_TRACKING
        raise Blocked("Condizione non supportata")

    def check_ain_mount(self, starting=False):
        self.check()
        require(self._roof() == r.ROOF_OPENED, "Movimenti Ain: tetto non completamente aperto")
        require(not self.blocked(), "Movimenti Ain bloccati da meteo o UPS")
        require(self.switches["FLAT_LIGHT"].get_status() == b.OFF, "Pannello Flat non spento")
        require(self._readable() and not self.mount.movement_failed,
                "Telemetria della montatura non disponibile")
        if starting:
            require(self.mount.speed in (t.SPEED_TRACKING, t.SPEED_NOT_TRACKING),
                    "Montatura già in movimento")

    def check_agent_action(self, key, connect):
        self.check()
        if key == "mount":
            require(self._on("TELE_SWITCH"), "Alimentatore telescopio spento")
            if not connect:
                require(self._roof() == r.ROOF_CLOSED, "Prima chiudi il tetto")
                require(not self._on("FLAT_LIGHT"), "Pannello Flat ancora acceso")
                require(all(s == c.CURTAIN_DISABLED for s in self._curtains()),
                        "Tende non disattivate")
                if self.mount.polling:
                    require(self._safe(), "Posizione della montatura non confermata")
        elif connect:
            require(self._on("CCD_SWITCH"), "Alimentatore CCD spento")

    async def issue(self, command, check):
        self.check()
        roof = self._roof()
        if _is_opening(command):
            require(not self.blocked(), "Meteo o UPS non permettono l'apertura")
        if _is_shutdown(command):
            require(roof == r.ROOF_CLOSED, "Prima chiudi il tetto")
            require(not self._on("FLAT_LIGHT"), "Pannello Flat ancora acceso")
            require(all(s == c.CURTAIN_DISABLED for s in self._curtains()),
                    "Tende non disattivate")
        target = command.WhichOneof("target")
        if target == "button":
            await self._issue_button(command.button, check)
        elif target == "telescope":
            await self._issue_telescope(command.telescope)
        elif target == "roof":
            await self._issue_roof(command.roof)
        elif target == "cover_mirror":
            await self._issue_cover_mirror(command.cover_mirror, check)
        elif target == "curtains":
            await self._issue_curtains(command.curtains, roof)
        else:
            raise Blocked("Comando non supportato")

    async def _issue_button(self, request, check):
        power_off = request.action == b.TURN_OFF
        if power_off and request.type in (b.TELE_SWITCH, b.CCD_SWITCH) and self.mount.polling:
            require(self._safe(), "Disconnetti CRaC o controlla la montatura")
        if power_off and request.type == b.TELE_SWITCH and self._on("TELE_SWITCH"):
            if self.mirror is not None:
                require(await self.condition(W.MIRROR_CLOSED), "Specchio non confermato chiuso")
            check()
            require(self._roof() == r.ROOF_CLOSED, "Tetto non chiuso")
        if request.type == b.FLAT_LIGHT and request.action == b.TURN_ON:
            require(await self.condition(W.FLAT_POSITION), "Telescopio fuori dalla posizione di Flat")
        if power_off and request.type == b.TELE_SWITCH and self.mount.polling:
            raise Blocked("Disconnetti CRaC prima di togliere alimentazione")
        await self.services["button"].SetAction(request, None)

    async def _issue_telescope(self, request):
        if request.action == t.TELESCOPE_DISCONNECT:
            await asyncio.to_thread(self.mount.polling_end)
        elif request.action == t.TELESCOPE_CONNECT:
            require(self._on("TELE_SWITCH"), "Alimentatore telescopio spento")
            self.mount.polling_start()
        elif request.action in (t.PARK_POSITION, t.FLAT_POSITION):
            if request.action == t.PARK_POSITION and self.mount.status == t.PARKED:
                require(self._readable(), "Telemetria di park non disponibile")
                self.sent_at = 0
                return
            require(self._readable() and self.mount.speed in (
                t.SPEED_TRACKING, t.SPEED_NOT_TRACKING), "Montatura non disponibile")
            require(self._roof() == r.ROOF_OPENED or (
                request.action == t.PARK_POSITION and self._roof() == r.ROOF_CLOSED and
                self.mount.status in (t.FLATTER, t.PARKED) and
                self.mount.aa_coords.alt <= self.max_alt),
                "Posizione del tetto incompatibile")
            await self.services["mount"].SetAction(
                t.TelescopeRequest(action=request.action), None)
            self.sent_at = monotonic()
        else:
            raise Blocked("Comando non supportato")

    async def _issue_roof(self, request):
        roof = self._roof()
        opening = request.action == r.OPEN
        require(self._safe(), "Posizione o velocità non sicure per il tetto")
        require(all(s == c.CURTAIN_DISABLED for s in self._curtains()),
                "Tende non disattivate")
        if roof == (r.ROOF_OPENED if opening else r.ROOF_CLOSED):
            return
        require(roof == (r.ROOF_CLOSED if opening else r.ROOF_OPENED),
                "Stato del tetto non valido")
        response = await self.services["roof"].SetAction(request, None)
        require(response.status == (r.ROOF_OPENING if opening else r.ROOF_CLOSING),
                "Movimento del tetto rifiutato")

    async def _issue_cover_mirror(self, request, check):
        require(self.mirror is not None, "Specchio escluso dalla prova. Ricrea la macro.")
        require(self._on("TELE_SWITCH"), "Alimentatore telescopio spento")
        opening = request.action == m.OPEN_COVER_MIRROR
        status = await asyncio.to_thread(self.mirror.get_status)
        check()
        if not opening and status == m.COVER_MIRROR_CLOSING:
            return
        if status == (m.COVER_MIRROR_OPENED if opening else m.COVER_MIRROR_CLOSED):
            return
        require(status == (m.COVER_MIRROR_CLOSED if opening else m.COVER_MIRROR_OPENED),
                "Specchio in movimento o stato non disponibile")
        if opening:
            require(not self.blocked(), "Apertura non consentita")
        operation = self.mirror.open if opening else self.mirror.close
        require(await operation(), "Comando dello specchio non inviato")

    async def _issue_curtains(self, request, roof):
        if request.action == c.ENABLE:
            require(roof == r.ROOF_OPENED and self._readable(),
                    "Attivazione delle tende non consentita")
        await self.services["curtains"].SetAction(request, None)

    async def confirmed(self, command):
        target = command.WhichOneof("target")
        if target == "button":
            return await self._confirmed_button(command.button)
        if target == "telescope":
            return await self._confirmed_telescope(command.telescope)
        if target == "curtains":
            return self._confirmed_curtains(command.curtains)
        if target == "roof":
            require(self._roof() not in (r.ROOF_ERROR, r.ROOF_DANGER), "Errore del tetto")
            return await self.condition(
                W.ROOF_OPENED if command.roof.action == r.OPEN else W.ROOF_CLOSED)
        if target == "cover_mirror":
            return await self.condition(
                W.MIRROR_OPENED if command.cover_mirror.action == m.OPEN_COVER_MIRROR
                else W.MIRROR_CLOSED)
        raise Blocked("Comando non supportato")

    async def _confirmed_button(self, request):
        name = b.ButtonType.Name(request.type)
        goal = b.ON if request.action == b.TURN_ON else b.OFF
        matched = self.switches[name].get_status() == goal
        if matched and request.type == b.FLAT_LIGHT and request.action == b.TURN_ON:
            return await self.condition(W.TRACKING)
        return matched

    async def _confirmed_telescope(self, request):
        if request.action == t.TELESCOPE_DISCONNECT:
            return not self.mount.polling
        if request.action == t.TELESCOPE_CONNECT:
            return await self.condition(W.CONNECTED)
        if request.autolight:
            self._light(self.mount.speed == t.SPEED_SLEWING)
        if self.mount.seconds_since_last_reading() > monotonic() - self.sent_at:
            return False
        require(not self.mount.movement_failed, "Movimento della montatura fallito")
        done = await self.condition(
            W.PARKED if request.action == t.PARK_POSITION else W.FLAT_POSITION)
        if done and request.autolight:
            self.finish()
        return done

    def _confirmed_curtains(self, request):
        sides = self._curtains()
        require(not any(s in (0, c.CURTAIN_DANGER, c.CURTAIN_ERROR) for s in sides),
                "Curtain error")
        if request.action == c.DISABLE:
            return all(s == c.CURTAIN_DISABLED for s in sides)
        return all(s not in (c.CURTAIN_DISABLED, c.CURTAIN_DISABLING) for s in sides)

    def _light(self, on):
        if on != self.light:
            light = self.switches["DOME_LIGHT"]
            light.on() if on else light.off()
            self.light = on

    def finish(self):
        self._light(False)
