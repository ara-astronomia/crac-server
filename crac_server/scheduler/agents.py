"""INDIGO Agent selections, separate from the CRaC mount polling switch."""

import asyncio
import configparser
import hashlib
import os
import tempfile
import time
from pathlib import Path

from crac_protobuf.scheduler_pb2 import DeviceCatalog, IndigoAgentCommand

from crac_server.scheduler.engine import Blocked, InvalidPlan


SLOTS = {
    "mount": ("Mount Agent", "FILTER_MOUNT_LIST", "MOUNT_EQUATORIAL_COORDINATES"),
    "camera": ("Imager Agent", "FILTER_CCD_LIST", "CCD_EXPOSURE"),
    "filterwheel": ("Imager Agent", "FILTER_WHEEL_LIST", "WHEEL_SLOT"),
    "focuser": ("Imager Agent", "FILTER_FOCUSER_LIST", "FOCUSER_POSITION"),
    "guide_camera": ("Guider Agent", "FILTER_CCD_LIST", "CCD_EXPOSURE"),
    "guider": ("Guider Agent", "FILTER_GUIDER_LIST", "GUIDER_GUIDE_RA"),
}
FIELDS = {
    "camera": ("dispositivi", "camera"),
    "filterwheel": ("dispositivi", "filterwheel"),
    "focuser": ("dispositivi", "focuser"),
    "guide_camera": ("autoguida", "camera"),
    "guider": ("autoguida", "guider"),
}
DEVICES = {
    IndigoAgentCommand.MOUNT: "mount",
    IndigoAgentCommand.CAMERA: "camera",
    IndigoAgentCommand.FILTERWHEEL: "filterwheel",
    IndigoAgentCommand.FOCUSER: "focuser",
    IndigoAgentCommand.GUIDE_CAMERA: "guide_camera",
    IndigoAgentCommand.GUIDER: "guider",
}

# Secondi minimi fra un re-invio della selezione e il successivo mentre l'agent e' in Alert
RETRY_INTERVAL = 5.0


def active(vector):
    return [i["name"] for i in vector.get("items", []) if i.get("value") is True]


def choices(vector):
    return [i["name"] for i in vector.get("items", []) if i["name"] != "NONE"]


class AgentDevices:
    def __init__(self, client, path, mount_name, *, mock_without_mirror=False):
        self.mock_without_mirror = mock_without_mirror
        self.client = client
        self.path = Path(path)
        self.mount_name = mount_name
        self.pending = None
        self.last_retry = 0.0
        self.saving = False
        self.names = self._read()

    def _read(self):
        ini = configparser.ConfigParser(interpolation=None)
        if self.path.exists():
            ini.read_string(self.path.read_text(encoding="utf-8"))
        return dict(mount=self.mount_name, **{
            key: ini.get(section, field, fallback="") for key, (section, field) in FIELDS.items()
        })

    def _write(self, names):
        ini = configparser.ConfigParser(interpolation=None)
        for key, (section, field) in FIELDS.items():
            if not ini.has_section(section):
                ini.add_section(section)
            ini.set(section, field, names[key])
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent,
                                         encoding="utf-8", delete=False) as handle:
            tmp = Path(handle.name)
            try:
                ini.write(handle)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)

    def get(self, device, prop):
        return self.client.get_property(device, prop, timeout=0) or {}

    async def refresh(self, pairs, timeout=1.5):
        """Accept only responses received after requesting a fresh enumeration."""
        old = {(d, n): self.client.get_property(d, n, timeout=0) for d, n in pairs}
        for d, n in old:
            if not await asyncio.to_thread(self.client.send, {
                    "getProperties": {"version": 768, "device": d, "name": n}}):
                return {}
        end = time.monotonic() + timeout
        while True:
            result = {}
            for pair, previous in old.items():
                current = self.client.get_property(*pair, timeout=0)
                if current and current is not previous:
                    result[pair] = current
            if len(result) == len(old) or time.monotonic() >= end:
                return result
            await asyncio.sleep(.05)

    async def catalog(self):
        data = await self.refresh([slot[:2] for slot in SLOTS.values()])
        result = DeviceCatalog(online=bool(data), mock_without_mirror=self.mock_without_mirror)
        for key, (agent, name, _) in SLOTS.items():
            vector = data.get((agent, name), {})
            assigned = active(vector)
            result.slots.add(key=key, agent=agent, property=name, selected=self.names[key],
                             choices=choices(vector), state=vector.get("state", "Non in linea"),
                             assigned=assigned[0] if len(assigned) == 1 else "")
        result.revision = self.revision()
        return result

    def revision(self):
        config = repr(sorted(self.names.items()))
        if self.mock_without_mirror:
            config += ":mock_without_mirror"
        return hashlib.sha256(config.encode()).hexdigest()

    async def save(self, request, engine):
        if self.saving or engine.busy or request.revision != self.revision():
            raise Blocked("Sequenza attiva o impostazioni cambiate. Ricarica la pagina.")
        if set(request.names) != set(FIELDS):
            raise InvalidPlan("Selezione incompleta o ruolo inatteso")
        self.saving = True
        try:
            result = await self.catalog()
            names = dict(request.names)
            for slot in result.slots:
                if slot.key == "mount":
                    continue
                value = names[slot.key]
                if value and value != slot.selected and value not in slot.choices:
                    raise InvalidPlan("Dispositivo non presente nell'elenco INDIGO")
                if value != value.strip() or any(ch in value for ch in "\r\n\0"):
                    raise InvalidPlan("Nome del dispositivo non valido")
                slot.selected = value
            used = [value for value in names.values() if value]
            if len(used) != len(set(used)):
                raise InvalidPlan("Lo stesso dispositivo non può coprire due ruoli")
            if not result.online or engine.busy:
                raise Blocked("INDIGO non disponibile o sequenza in corso")
            await asyncio.to_thread(self._write, names)
            self.names = dict(mount=self.mount_name, **names)
            result.revision = self.revision()
            return result
        finally:
            self.saving = False

    def validate(self, plan, result):
        if plan.device_revision and plan.device_revision != self.revision():
            result.errors.append("Impostazioni cambiate. Aggiorna i dispositivi prima di avviare.")
        for index, step in enumerate(plan.steps, 1):
            if not step.HasField("command"):
                continue
            command = step.command
            if command.WhichOneof("target") != "indigo_agent":
                continue
            key = DEVICES.get(command.indigo_agent.device)
            if key is None:
                continue
            if not self.names[key]:
                result.errors.append(f"Passo {index} · Configura {key} in Impostazioni")
            else:
                result.warnings.append(f"Passo {index} · {SLOTS[key][0]} · {self.names[key]}")
        result.valid = not result.errors

    async def issue(self, command, ready, guard):
        key = DEVICES[command.device]
        connect = command.connect
        agent, name, prop = SLOTS[key]
        device = self.names[key]
        if not device:
            raise Blocked(f"Dispositivo non configurato: {key}")
        self.pending = None
        end = time.monotonic() + 120
        while True:
            await ready()
            guard(key, connect)
            pairs = [(agent, name), (device, "CONNECTION"), (agent, "AGENT_START_PROCESS")]
            if not connect:
                pairs.append((agent, prop))
            data = await self.refresh(pairs)
            await ready()
            guard(key, connect)
            if time.monotonic() >= end:
                listing = data.get((agent, name), {})
                connection = data.get((device, "CONNECTION"), {})
                raise Blocked(
                    f"INDIGO non pronto: {agent} / {device} · "
                    f"{name}: {listing.get('state', 'nessuna risposta')} · "
                    f"Dispositivi: {', '.join(choices(listing)) or 'nessuno'} · "
                    f"CONNECTION: {connection.get('state', 'nessuna risposta')}"
                )
            if any(data.get(pair) is not self.client.get_property(*pair, 0) for pair in pairs[:2]):
                await asyncio.sleep(.2)
                continue
            v = data.get((agent, name), {})
            raw = data.get((device, "CONNECTION"), {})
            if "Alert" in (v.get("state"), raw.get("state")):
                raise Blocked(f"INDIGO in Alert: {agent} / {device}")
            if v.get("state") == "Ok" and device in choices(v) and raw.get("state") == "Ok":
                break
            await asyncio.sleep(.5)
        if v.get("rule") != "OneOfMany" or v.get("perm") != "rw":
            raise Blocked(f"Elenco non modificabile: {name}")
        selected = active(v)
        if selected not in (["NONE"], [device]):
            raise Blocked(f"{agent}: assegnazione diversa, nessuna sostituzione")
        target = device if connect else "NONE"
        self.pending = ((command.device, command.connect), device, target, time.monotonic())
        self.last_retry = 0.0
        if selected == [target]:
            if active(raw) != (["CONNECTED"] if connect else ["DISCONNECTED"]):
                raise Blocked(f"{device}: stato fisico incompatibile con l'elenco")
            return
        if active(raw) != (["DISCONNECTED"] if connect else ["CONNECTED"]):
            raise Blocked(f"{device}: connessione diretta o altro Agent")
        process = self.get(agent, "AGENT_START_PROCESS")
        if (agent, "AGENT_START_PROCESS") not in data or process.get("state") not in ("Ok", "Idle"):
            raise Blocked(f"{agent}: processo occupato o in errore")
        if not connect and self.get(agent, prop).get("state") not in ("Ok", "Idle"):
            raise Blocked(f"{device}: operazione in corso")
        guard(key, connect)
        if not await asyncio.to_thread(self.client.send, {"newSwitchVector": {
                "device": agent, "name": name, "items": [{"name": target, "value": True}]}}):
            raise Blocked(f"Invio fallito: {name}")

    async def _resend_selection(self, agent, name, target):
        sent = await asyncio.to_thread(self.client.send, {"newSwitchVector": {
            "device": agent, "name": name, "items": [{"name": target, "value": True}]}})
        if not sent:
            raise Blocked(f"Invio fallito: {name}")

    async def confirmed(self, command):
        key = DEVICES[command.device]
        connect = command.connect
        agent, name, prop = SLOTS[key]
        sent, device, target, started = self.pending
        if (command.device, command.connect) != sent:
            raise Blocked(f"Nessuna conferma da {agent} per {device}")
        elapsed = time.monotonic() - started
        v = self.get(agent, name)
        raw = self.get(device, "CONNECTION")
        alert = "Alert" in (v.get("state"), raw.get("state"))
        if elapsed > 140:
            raise Blocked(f"{agent}: errore su {device}" if alert else
                          f"Nessuna conferma da {agent} per {device}")
        if alert:
            if not connect:
                raise Blocked(f"{agent}: errore su {device}")
            # L'agent non ritenta la connessione: su Alert re-inviamo la selezione
            if elapsed - self.last_retry >= RETRY_INTERVAL:
                self.last_retry = elapsed
                await self._resend_selection(agent, name, target)
            return False
        if v.get("state") != "Ok" or active(v) != [target]:
            return False
        if raw.get("state") != "Ok" or active(raw) != (["CONNECTED"] if connect else ["DISCONNECTED"]):
            return False
        pairs = [(agent, name), (device, "CONNECTION")]
        if connect:
            pairs.append((agent, prop))
        fresh = await self.refresh(pairs)
        if len(fresh) != len(pairs):
            return False
        v, raw = (fresh[pair] for pair in pairs[:2])
        return (v["state"] == raw["state"] == "Ok" and active(v) == [target]
                and active(raw) == (["CONNECTED"] if connect else ["DISCONNECTED"])
                and (not connect or fresh[agent, prop]["state"] in ("Ok", "Idle")))
