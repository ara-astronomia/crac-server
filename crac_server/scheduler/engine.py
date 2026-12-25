"""One asynchronous sequence per observatory, owned by the server loop."""

import asyncio
import logging
import time
import uuid
from collections import OrderedDict

from crac_server.scheduler.ain import Session, AinError, compile_ain
from crac_server.scheduler.native import NativeSession, tasks_for
from crac_protobuf.scheduler_pb2 import Command, ControlRequest, Run, Validation, Wait


class Blocked(Exception):
    """Execution cannot proceed safely."""


class InvalidPlan(ValueError):
    """Invalid or inconsistent request."""


def validate(plan):
    result = Validation()
    if not plan.name.strip() or len(plan.name) > 80:
        result.errors.append("Nome richiesto, massimo 80 caratteri")
    if not 1 <= len(plan.steps) <= 500:
        result.errors.append("Servono da 1 a 500 passaggi")
        return result
    earliest = int(time.time() * 1000)
    outstanding = False
    if plan.ByteSize() > 512 * 1024:
        result.errors.append("Sequenza oltre 512 KiB")
        return result
    for index, step in enumerate(plan.steps, 1):
        error = None
        if outstanding and not step.HasField("wait"):
            error = "Inserire WAIT · Completamento sequenza INDIGO prima di altri comandi"
        elif step.HasField("ain"):
            try:
                if step.ain.tasks:
                    tasks_for(step.ain)
                    result.warnings.append(f"{index}. Scheduler INDIGO · coda vuota e senza hook richiesta")
                else:
                    compile_ain(step.ain, "validation")
                outstanding = step.ain.background
            except ValueError as exc:
                error = str(exc)
        elif step.HasField("command"):
            cmd = step.command
            if not cmd.action or cmd.action not in Command.Action.values():
                error = "Comando sconosciuto"
            elif cmd.autolight and cmd.action not in (Command.PARK, Command.FLAT):
                error = "AutoLight richiede Park o Flat"
            elif cmd.action in (Command.ROOF_CLOSE, Command.ROOF_OPEN):
                result.warnings.append(f"{index}. Verifica posizione e orari di INDIGO")
        else:
            wait = step.wait
            trigger = wait.WhichOneof("trigger")
            if trigger == "condition":
                if not wait.condition or wait.condition not in Wait.Condition.values():
                    error = "Condizione sconosciuta"
                elif not wait.timeout_seconds:
                    error = "Timeout richiesto"
                elif wait.condition == Wait.AIN_FINISHED:
                    if not outstanding or wait.require_transition:
                        error = "WAIT INDIGO richiede una sequenza in corso senza attesa automatica"
                    outstanding = False
                elif wait.condition == Wait.MANUAL and wait.require_transition:
                    error = "Conferma manuale incompatibile con transizione"
            elif wait.timeout_seconds or wait.require_transition:
                error = "Timeout e transizione richiedono una condizione"
            elif trigger == "delay_seconds" and wait.delay_seconds:
                earliest += wait.delay_seconds * 1000
            elif trigger == "until_unix_ms" and earliest < wait.until_unix_ms <= 253402300799999:
                earliest = wait.until_unix_ms
            else:
                error = "Attesa assente, scaduta o incompatibile con le attese precedenti"
        if error:
            result.errors.append(f"{index}. {error}")
    if outstanding:
        result.errors.append("Manca WAIT · Completamento sequenza INDIGO")
    result.valid = not result.errors
    return result


class Engine:
    """Pause stops advancement. It never reissues or reverses a command."""

    def __init__(self, devices, interval=0.25, command_timeout=300, agents=None):
        self.ain = None
        self.agents = agents
        self.devices = devices
        self.interval = interval
        self.command_timeout = command_timeout
        self.run = Run()
        self.task = None
        self.history = OrderedDict()
        self.wake = asyncio.Event()
        self.resume_count = 0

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
            raise InvalidPlan("Identificativo richiesta mancante o troppo lungo")
        data = request.plan.SerializeToString()
        if key in self.history:
            prior, run = self.history[key]
            if prior != data:
                raise InvalidPlan("Identificativo già utilizzato per un altro piano")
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
        self.history[key] = (data, self.run)
        if len(self.history) > 128:
            self.history.popitem(last=False)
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
            self.stop("Arresto richiesto. Verifica eventuali movimenti in corso.")
        elif request.action == ControlRequest.PAUSE and self.run.state == Run.RUNNING:
            self.run.state = Run.PAUSED
        elif request.action == ControlRequest.RESUME and self.run.state == Run.PAUSED:
            self.devices.check()
            self.run.state = Run.RUNNING
            self.resume_count += 1
        else:
            raise Blocked("Transizione non ammessa")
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

    async def _tick(self, seconds):
        try:
            await asyncio.wait_for(self.wake.wait(), min(seconds, self.interval))
        except TimeoutError:
            pass
        self.wake.clear()

    def _check(self):
        if not self.active:
            raise Blocked("Arresto")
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
            self.run.detail = "Verifica Scheduler Agent"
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
                await self._pause("Timeout INDIGO · Riprendi per continuare l’attesa")
                remaining = timeout
                continue
            await self._tick(self.interval)
            if remaining is not None:
                remaining -= time.monotonic() - start

    async def _ain_step(self, step):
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
                # Once sent, resume only queries the original execution.
                launch = not self.ain.sent
                force = not launch
                help_text = ("Correggi e premi Riprendi per tentare l’avvio." if launch else
                             "Riprendi richiede lo stato a INDIGO senza ripetere le pose.")
                await self._pause(f"{self.ain.item.filename} · {exc} · {help_text}")

    async def _wait(self, wait):
        if wait.condition == Wait.MANUAL:
            await self._pause("Conferma manuale richiesta · Riprendi per proseguire")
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
                        await self._pause(f"{self.ain.item.filename} · {exc} · Verifica Ain")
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
                await self._pause("Timeout · Riprendi per riprovare la stessa attesa")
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
            from crac_server.scheduler.agents import ACTIONS

            if command.action in ACTIONS:
                if not self.agents:
                    raise Blocked("Agent INDIGO non configurati")
                await self.agents.issue(command.action, self._ready,
                                        self.devices.check_agent_action)
                while True:
                    self._check()
                    if await self.agents.confirmed(command.action):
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
                    self.run.detail = Command.Action.Name(step.command.action)
                    await self._command(step.command)
                else:
                    self.run.detail = (Wait.Condition.Name(step.wait.condition)
                                       if step.wait.condition else step.wait.WhichOneof("trigger"))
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
                    "Timeout comando" if isinstance(exc, TimeoutError) else "Errore dispositivo")
        finally:
            if self.ain is not None:
                try:
                    await self.ain.control(abort=True)
                except AinError:
                    self.run.detail += " · Arresto INDIGO non confermato"
                finally:
                    self.ain = None
            self.devices.finish()
