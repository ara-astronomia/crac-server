"""One asynchronous sequence per observatory, owned by the server loop."""

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from crac_protobuf import button_pb2 as b, cover_mirror_pb2 as m
from crac_protobuf import curtains_pb2 as c, roof_pb2 as r, telescope_pb2 as t
from crac_protobuf.scheduler_pb2 import (
    ControlRequest, IndigoAgentCommand, Run, Validation, Wait)

from crac_server.scheduler.ain import Session, AinError, compile_ain
from crac_server.scheduler.native import NativeSession, tasks_for

HISTORY_TTL_SECONDS = 24 * 3600
HISTORY_MAX_ENTRIES = 128

TELESCOPE_ACTION_LABELS = {
    t.TELESCOPE_CONNECT: 'Connessione', t.TELESCOPE_DISCONNECT: 'Disconnessione',
    t.PARK_POSITION: 'Park', t.FLAT_POSITION: 'Posizione Flat',
}
ROOF_ACTION_LABELS = {r.OPEN: 'Apertura', r.CLOSE: 'Chiusura'}
BUTTON_TYPE_LABELS = {
    b.TELE_SWITCH: 'Alimentatore telescopio', b.CCD_SWITCH: 'Alimentatore CCD',
    b.FLAT_LIGHT: 'Pannello Flat',
}
BUTTON_ACTION_LABELS = {b.TURN_ON: 'Accensione', b.TURN_OFF: 'Spegnimento'}
CURTAINS_ACTION_LABELS = {c.ENABLE: 'Attivazione', c.DISABLE: 'Disattivazione'}
MIRROR_ACTION_LABELS = {m.OPEN_COVER_MIRROR: 'Apertura', m.CLOSE_COVER_MIRROR: 'Chiusura'}
AGENT_DEVICE_LABELS = {
    IndigoAgentCommand.MOUNT: 'Montatura', IndigoAgentCommand.CAMERA: 'Camera',
    IndigoAgentCommand.FILTERWHEEL: 'Ruota portafiltri', IndigoAgentCommand.FOCUSER: 'Fuocheggiatore',
    IndigoAgentCommand.GUIDE_CAMERA: 'Camera guida', IndigoAgentCommand.GUIDER: 'Uscita di guida',
}
CONDITION_LABELS = {
    Wait.INDIGO_AVAILABLE: 'Disponibilità su INDIGO', Wait.CONNECTED: 'Connessione CRaC',
    Wait.INDIGO_DISCONNECTED: 'Disconnessione da INDIGO', Wait.PARKED: 'Park completato',
    Wait.FLAT_POSITION: 'Posizione Flat', Wait.SAFE_POSITION: 'Posizione sicura',
    Wait.TRACKING: 'Tracking attivo', Wait.UNTRACKED: 'Tracking disattivato',
    Wait.ROOF_OPENED: 'Tetto aperto', Wait.ROOF_CLOSED: 'Tetto chiuso',
    Wait.MIRROR_OPENED: 'Specchio aperto', Wait.MIRROR_CLOSED: 'Specchio chiuso',
    Wait.CURTAINS_DOWN: 'Tende abbassate', Wait.MANUAL: 'Conferma manuale',
    Wait.AIN_FINISHED: 'Completamento sequenza INDIGO',
}
TRIGGER_LABELS = {'delay_seconds': 'Attesa temporizzata', 'until_unix_ms': 'Attesa fino a data e ora'}


class Blocked(Exception):
    """Execution cannot proceed safely."""


class InvalidPlan(ValueError):
    """Invalid or inconsistent request."""


def _validate_command(cmd, result, index):
    """Return the error message for a DeviceCommand, or None if acceptable."""
    target = cmd.WhichOneof("target")
    if target == "telescope":
        request = cmd.telescope
        if request.action not in (t.TELESCOPE_CONNECT, t.TELESCOPE_DISCONNECT,
                                  t.PARK_POSITION, t.FLAT_POSITION):
            return "Comando sconosciuto"
        if request.autolight and request.action not in (t.PARK_POSITION, t.FLAT_POSITION):
            return "AutoLight richiede Park o Flat"
    elif target == "roof":
        if cmd.roof.action not in (r.OPEN, r.CLOSE):
            return "Comando sconosciuto"
        result.warnings.append(f"{index}. Controlla posizione e schedulazioni INDIGO")
    elif target == "button":
        request = cmd.button
        if (request.type not in (b.TELE_SWITCH, b.CCD_SWITCH, b.FLAT_LIGHT)
                or request.action not in (b.TURN_ON, b.TURN_OFF)):
            return "Comando sconosciuto"
    elif target == "curtains":
        if cmd.curtains.action not in (c.ENABLE, c.DISABLE):
            return "Comando sconosciuto"
    elif target == "cover_mirror":
        if cmd.cover_mirror.action not in (m.OPEN_COVER_MIRROR, m.CLOSE_COVER_MIRROR):
            return "Comando sconosciuto"
    elif target == "indigo_agent":
        device = cmd.indigo_agent.device
        if not device or device not in IndigoAgentCommand.Device.values():
            return "Comando sconosciuto"
    else:
        return "Comando sconosciuto"
    return None


def describe(command):
    """Human-readable label of a DeviceCommand for the run detail."""
    target = command.WhichOneof("target")
    if target == "telescope":
        action = TELESCOPE_ACTION_LABELS.get(
            command.telescope.action, t.TelescopeAction.Name(command.telescope.action))
        return f"Telescopio · {action}"
    if target == "roof":
        action = ROOF_ACTION_LABELS.get(command.roof.action, r.RoofAction.Name(command.roof.action))
        return f"Tetto · {action}"
    if target == "button":
        request = command.button
        kind = BUTTON_TYPE_LABELS.get(request.type, b.ButtonType.Name(request.type))
        action = BUTTON_ACTION_LABELS.get(request.action, b.ButtonAction.Name(request.action))
        return f"{kind} · {action}"
    if target == "curtains":
        action = CURTAINS_ACTION_LABELS.get(
            command.curtains.action, c.CurtainsAction.Name(command.curtains.action))
        return f"Tende · {action}"
    if target == "cover_mirror":
        action = MIRROR_ACTION_LABELS.get(
            command.cover_mirror.action, m.CoverMirrorAction.Name(command.cover_mirror.action))
        return f"Specchio · {action}"
    if target == "indigo_agent":
        request = command.indigo_agent
        verb = "connessione" if request.connect else "disconnessione"
        device = AGENT_DEVICE_LABELS.get(
            request.device, IndigoAgentCommand.Device.Name(request.device))
        return f"Agent INDIGO · {device} · {verb}"
    return "Comando sconosciuto"


def validate(plan):
    result = Validation()
    if not plan.name.strip() or len(plan.name) > 80:
        result.errors.append("Nome obbligatorio, massimo 80 caratteri")
    if not 1 <= len(plan.steps) <= 500:
        result.errors.append("Servono da 1 a 500 passi")
        return result
    earliest = int(time.time() * 1000)
    outstanding = False
    if plan.ByteSize() > 512 * 1024:
        result.errors.append("La sequenza supera 512 KiB")
        return result
    for index, step in enumerate(plan.steps, 1):
        error = None
        if outstanding and not step.HasField("wait"):
            error = "Inserisci WAIT · Completamento sequenza INDIGO prima di altri comandi"
        elif step.HasField("ain"):
            try:
                if step.ain.tasks:
                    tasks_for(step.ain)
                    result.warnings.append(f"{index}. Scheduler INDIGO · coda vuota e nessun hook richiesto")
                else:
                    compile_ain(step.ain, "validation")
                outstanding = step.ain.background
            except ValueError as exc:
                error = str(exc)
        elif step.HasField("command"):
            error = _validate_command(step.command, result, index)
        else:
            wait = step.wait
            trigger = wait.WhichOneof("trigger")
            if trigger == "condition":
                if not wait.condition or wait.condition not in Wait.Condition.values():
                    error = "Condizione sconosciuta"
                elif not wait.timeout_seconds:
                    error = "Timeout obbligatorio"
                elif wait.condition == Wait.AIN_FINISHED:
                    if not outstanding or wait.require_transition:
                        error = "WAIT INDIGO richiede una sequenza in corso senza attesa automatica"
                    outstanding = False
                elif wait.condition == Wait.MANUAL and wait.require_transition:
                    error = "Conferma manuale incompatibile con la transizione"
            elif wait.timeout_seconds or wait.require_transition:
                error = "Timeout e transizione richiedono una condizione"
            elif trigger == "delay_seconds" and wait.delay_seconds:
                earliest += wait.delay_seconds * 1000
            elif trigger == "until_unix_ms" and earliest < wait.until_unix_ms <= 253402300799999:
                earliest = wait.until_unix_ms
            else:
                error = "Attesa mancante, scaduta o incompatibile con le attese precedenti"
        if error:
            result.errors.append(f"{index}. {error}")
    if outstanding:
        result.errors.append("Manca WAIT · Completamento sequenza INDIGO")
    result.valid = not result.errors
    return result


class Engine:
    """Pause stops advancement. It never reissues or reverses a command."""

    def __init__(self, devices, interval=0.25, command_timeout=300, agents=None,
                 history_path=None):
        self.ain = None
        self.agents = agents
        self.devices = devices
        self.interval = interval
        self.command_timeout = command_timeout
        self.run = Run()
        self.task = None
        self.history = OrderedDict()
        self.history_path = Path(history_path) if history_path else None
        self.wake = asyncio.Event()
        self.resume_count = 0
        if self.history_path:
            self._load_history()

    def _load_history(self):
        """Reload persisted idempotency entries, dropping the expired ones."""
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        now_ms = int(time.time() * 1000)
        for entry in data.get("entries", []):
            if now_ms - entry.get("updated_unix_ms", 0) > HISTORY_TTL_SECONDS * 1000:
                continue
            try:
                run = ParseDict(entry["run"], Run())
                plan_hash = entry["plan_sha256"]
                request_id = entry["request_id"]
            except (KeyError, ParseError, TypeError):
                continue
            self.history[request_id] = (plan_hash, run)

    def _save_history(self):
        """Persist the idempotency history atomically, so a retry after a
        restart returns the original run instead of re-executing the plan."""
        if not self.history_path:
            return
        entries = [{
            "request_id": key,
            "plan_sha256": plan_hash,
            "run": MessageToDict(run, preserving_proto_field_name=True),
            "updated_unix_ms": int(time.time() * 1000),
        } for key, (plan_hash, run) in self.history.items()]
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.history_path.parent,
                                         encoding="utf-8", delete=False) as handle:
            tmp = Path(handle.name)
            try:
                json.dump({"version": 1, "entries": entries}, handle)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(tmp, self.history_path)
            finally:
                tmp.unlink(missing_ok=True)

    def _schedule_save(self):
        """Save off the event loop when one is running (production), inline
        in synchronous contexts (tests)."""
        if not self.history_path:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._save_history()
            return
        loop.create_task(asyncio.to_thread(self._save_history))

    def current(self):
        return Run.FromString(self.run.SerializeToString())

    @property
    def active(self):
        return self.run.state in (Run.RUNNING, Run.PAUSED)

    @property
    def busy(self):
        return self.active or (self.task is not None and not self.task.done())

    def validate(self, plan):
        result = validate(plan)
        if not self.agents and any(step.HasField("ain") for step in plan.steps):
            result.errors.append("Agent INDIGO non configurati")
            result.valid = False
        if self.agents and result.valid:
            self.agents.validate(plan, result)
        return result

    def start(self, request):
        key = request.request_id
        if not key.strip() or len(key) > 128:
            raise InvalidPlan("Identificativo di richiesta mancante o troppo lungo")
        data = request.plan.SerializeToString()
        plan_hash = hashlib.sha256(data).hexdigest()
        if key in self.history:
            prior_hash, run = self.history[key]
            if prior_hash != plan_hash:
                raise InvalidPlan("Identificativo già usato per un altro piano")
            return Run.FromString(run.SerializeToString())
        check = self.validate(request.plan)
        if not check.valid:
            raise InvalidPlan("; ".join(check.errors))
        if self.busy or (self.agents and self.agents.saving):
            raise Blocked("Sequenza già attiva o in arresto")
        self.devices.check()
        if request.quick_action:
            allowed, reason = self.devices.quick_action()
            if request.quick_action != allowed:
                raise Blocked("Comando non disponibile. " + reason)
        self.run = Run(run_id=uuid.uuid4().hex, state=Run.RUNNING, name=request.plan.name,
                       started_unix_ms=int(time.time()*1000))
        self.history[key] = (plan_hash, self.run)
        if len(self.history) > HISTORY_MAX_ENTRIES:
            self.history.popitem(last=False)
        self._schedule_save()
        self.wake.clear()
        self.task = asyncio.create_task(self._execute(type(request.plan).FromString(data)))
        return self.current()

    def dashboard(self):
        result = self.current()
        if not self.busy and not (self.agents and self.agents.saving):
            result.available_action, result.quick_message = self.devices.quick_action()
        if self.ain and self.ain.started and self.run.state == Run.RUNNING:
            try:
                _, progress = self.ain.progress()
                if progress != result.detail:
                    result.detail += ' · ' + progress
            except AinError as exc:
                result.detail = str(exc)
        return result

    def control(self, request):
        if request.run_id != self.run.run_id or not self.active:
            raise Blocked("Sequenza non attiva")
        if request.action == ControlRequest.STOP:
            self.stop("Arresto richiesto. Controlla eventuali movimenti in corso.")
        elif request.action == ControlRequest.PAUSE and self.run.state == Run.RUNNING:
            self.run.state = Run.PAUSED
        elif request.action == ControlRequest.RESUME and self.run.state == Run.PAUSED:
            self.devices.check()
            self.run.state = Run.RUNNING
            self.resume_count += 1
        else:
            raise Blocked("Transizione non consentita")
        self.wake.set()
        return self.current()

    def stop(self, reason):
        if self.active:
            self.run.state = Run.STOPPED
            self.run.detail = reason
            self.wake.set()

    async def close(self):
        self.stop("Server in arresto")
        if self.task:
            await self.task
        await asyncio.to_thread(self._save_history)

    async def _tick(self, seconds):
        try:
            await asyncio.wait_for(self.wake.wait(), min(seconds, self.interval))
        except TimeoutError:
            pass
        self.wake.clear()

    def _check(self):
        if not self.active:
            raise Blocked("Sequenza fermata")
        self.devices.check()
        if self.ain and self.ain.uses_mount and self.ain.sent:
            self.devices.check_ain_mount()

    async def _ready(self):
        self._check()
        while self.run.state == Run.PAUSED:
            if self.ain and self.ain.started:
                await self.ain.control(pause=True)
            await self._tick(self.interval)
            self._check()
        if self.ain and self.ain.paused:
            await self.ain.control(pause=False)

    async def _pause(self, reason):
        self.run.state = Run.PAUSED
        self.run.detail = reason
        await self._ready()

    async def _ain_ready(self):
        await self._ready()
        if self.ain.uses_camera:
            self.devices.check_agent_action("camera", True)
        if self.ain.uses_mount:
            self.devices.check_ain_mount(starting=True)

    async def _ain_start(self, item):
        self.run.detail = f"{item.filename} · Connessione allo Scripting Agent"
        self.ain = NativeSession(self.agents, item) if item.tasks else Session(self.agents, item)
        if item.tasks:
            self.run.detail = "Controllo dello Scheduler Agent"
        await self._ain_ready()
        await self.ain.start(self._ain_ready)

    async def _ain_finish(self, timeout=None, *, force=False):
        remaining = timeout
        while True:
            await self._ready()
            start = time.monotonic()
            try:
                done, detail = await self.ain.read_progress(force=force)
            except AinError:
                self._check()
                raise
            self._check()
            if self.run.state == Run.PAUSED:
                continue
            self.run.detail = detail
            force = False
            if self.ain.fraction is not None:
                self.run.step_fraction = self.ain.fraction
            if done:
                self.ain = None
                return
            if remaining is not None and remaining <= 0:
                await self._pause("Timeout INDIGO · Riprendi per continuare ad attendere")
                remaining = timeout
                continue
            await self._tick(self.interval)
            if remaining is not None:
                remaining -= time.monotonic() - start

    async def _ain_step(self, step):
        """After a send failure, resume only queries the original execution:
        launch stays false once the script was sent, so it is never reissued."""
        launch = step.HasField("ain")
        force = False
        while True:
            try:
                if launch:
                    await self._ain_start(step.ain)
                    if step.ain.background:
                        return
                await self._ain_finish(step.wait.timeout_seconds or None, force=force)
                return
            except AinError as exc:
                self._check()
                launch = not self.ain.sent
                force = not launch
                help_text = ("Correggi e premi Riprendi per riprovare il lancio." if launch else
                             "Riprendi interroga lo stato INDIGO senza ripetere le esposizioni.")
                await self._pause(f"{self.ain.item.filename} · {exc} · {help_text}")

    async def _wait(self, wait):
        if wait.condition == Wait.MANUAL:
            await self._pause("Conferma manuale richiesta · Riprendi per continuare")
            return
        armed = not wait.require_transition
        remaining = wait.timeout_seconds or wait.delay_seconds
        duration = wait.delay_seconds
        while True:
            await self._ready()
            if self.ain and self.ain.started:
                force = False
                while True:
                    try:
                        await self.ain.read_progress(force=force)
                        await self._ready()
                        break
                    except AinError as exc:
                        self._check()
                        await self._pause(f"{self.ain.item.filename} · {exc} · Controlla Ain")
                        force = True
            if wait.HasField("until_unix_ms"):
                remaining = wait.until_unix_ms / 1000 - time.time()
                if not duration:
                    duration = remaining
            if duration > 0 and not wait.condition:
                self.run.step_fraction = max(0, min(1, 1 - remaining / duration))
            if remaining <= 0:
                if not wait.condition:
                    return
                await self._pause("Timeout · Riprendi per ripetere la stessa attesa")
                remaining = wait.timeout_seconds
                armed = not wait.require_transition
                self.run.detail = Wait.Condition.Name(wait.condition)
                continue
            started = time.monotonic()
            generation = self.resume_count
            if wait.condition:
                try:
                    async with asyncio.timeout(remaining):
                        state = await self.devices.condition(wait.condition)
                except TimeoutError:
                    remaining = 0
                    continue
                self._check()
                if self.run.state == Run.PAUSED or generation != self.resume_count:
                    continue
                if state is False:
                    armed = True
                if state is True and armed and time.monotonic() - started < remaining:
                    return
            await self._tick(remaining)
            remaining -= time.monotonic() - started

    async def _command(self, command):
        async with asyncio.timeout(self.command_timeout):
            if command.WhichOneof("target") == "indigo_agent":
                if not self.agents:
                    raise Blocked("Agent INDIGO non configurati")
                await self.agents.issue(command.indigo_agent, self._ready,
                                        self.devices.check_agent_action)
                while True:
                    self._check()
                    if await self.agents.confirmed(command.indigo_agent):
                        return
                    await self._tick(self.interval)
            await self.devices.issue(command, self._check)
            while True:
                self._check()
                if await self.devices.confirmed(command):
                    return
                await self._tick(self.interval)

    async def _execute(self, plan):
        try:
            for index, step in enumerate(plan.steps, 1):
                await self._ready()
                self.run.ClearField("step_fraction")
                self.run.step_number = index
                if step.HasField("ain") or step.wait.condition == Wait.AIN_FINISHED:
                    await self._ain_step(step)
                elif step.HasField("command"):
                    self.run.detail = describe(step.command)
                    await self._command(step.command)
                else:
                    if step.wait.condition:
                        self.run.detail = CONDITION_LABELS.get(
                            step.wait.condition, Wait.Condition.Name(step.wait.condition))
                    else:
                        trigger = step.wait.WhichOneof("trigger")
                        self.run.detail = TRIGGER_LABELS.get(trigger, trigger)
                    await self._wait(step.wait)
            await self._ready()
            self.run.step_fraction = 1
            self.run.state = Run.COMPLETED
            self.run.detail = "Sequenza completata"
        except Exception as exc:
            if self.active:
                logging.getLogger(__name__).exception("Sequence failed")
                self.run.state = Run.FAILED
                self.run.detail = str(exc) if isinstance(exc, (Blocked, AinError)) else (
                    "Timeout del comando" if isinstance(exc, TimeoutError) else "Errore del dispositivo")
        finally:
            if self.ain is not None:
                try:
                    await self.ain.control(abort=True)
                except AinError:
                    self.run.detail += " · Arresto INDIGO non confermato"
                finally:
                    self.ain = None
            self.devices.finish()
            await asyncio.to_thread(self._save_history)
