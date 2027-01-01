"""One exclusive Scheduler Agent queue. Never evaluate uploaded JS."""
import asyncio
import re

from crac_server.scheduler.ain import Session, AinError, values
from crac_server.scheduler.indigo_methods import (
    MAX_SOURCE_BYTES, START_CALL, compile_calls, flags_for, requirements,
    valid_indigo_filename)

DEVICE = 'Scheduler Agent'
PREFIX = 'AGENT_SCHEDULER_'
START = 'AGENT_START_PROCESS'
PROGRESS = PREFIX + 'TASK_PROGRESS'
TASKS, CURRENT, STATE, HOOKS, ROLES, ADD = (
    PREFIX + k for k in ('TASKS', 'CURRENT', 'STATE', 'HOOKS', 'AGENTS', 'ADD_TASK'))
INIT = 'var sequence = new Sequence(scheduler_task.name);'


def parse_task(file):
    """Parse one .task file into (name, script). Calls are rebuilt through
    compile_calls, the shared restricted compiler used for Ain sequences."""
    if (not valid_indigo_filename(file.filename, 'task')
            or len(file.source.encode()) > MAX_SOURCE_BYTES):
        raise ValueError('File .task non valido o supera 64 KiB')
    lines = [line.strip() for line in file.source.lstrip('\ufeff').splitlines() if line.strip()]
    header = {}
    while lines and lines[0].startswith('//'):
        match = re.fullmatch(r'//\s*@([a-z]+)\s+([A-Za-z0-9 ._:,+<>#-]{1,100})', lines.pop(0))
        if not match or match[1] in header or match[1] not in (
                'task','observer','priority','target','altitude','airmass','duration','pi','project'):
            raise ValueError('Direttiva Task non supportata o duplicata')
        header[match[1]] = match[2]
    name = header.get('task')
    if not name or lines[:1] != [INIT] or lines[-1:] != [START_CALL]:
        raise ValueError('Obbligatori: @task, Sequence(scheduler_task.name) e sequence.start()')
    if 'target' in header and not re.fullmatch(
            r'(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)? [+-]?(?:[0-8]\d):[0-5]\d:[0-5]\d(?:\.\d+)?', header['target']):
        raise ValueError('Coordinate @target non valide')
    calls = compile_calls(lines[1:-1], task=True, target='target' in header)
    calls.append(START_CALL)
    script = '\n'.join([*(f'// @{k} {v}' for k,v in header.items()), INIT, *calls])
    return name, script


def tasks_for(item):
    if item.background or item.source or not 1 <= len(item.tasks) <= 32:
        raise ValueError('Scheduler INDIGO richiede 1-32 Task con attesa di completamento')
    tasks = {}
    for file in item.tasks:
        try:
            name, code = parse_task(file)
        except ValueError as exc:
            raise ValueError(f'{file.filename}: {exc}') from exc
        if name.casefold() in tasks:
            raise ValueError('Nome @task duplicato: ' + name)
        tasks[name.casefold()] = code
    return list(tasks.values())


class NativeSession(Session):
    def __init__(self, agents, item):
        self.agents, self.item = agents, item
        self.scripts = tasks_for(item)
        self._requirements = requirements('\n'.join(self.scripts))
        self._flags = flags_for(self._requirements)
        self.uses_camera = True
        self.uses_mount = self._flags.mount
        self.sent = self.started = self.paused = False
        self.fraction = 0
        self.ids = set()
        self.last = (False, 'INDIGO Scheduler launch')

    async def snapshot(self, *names):
        pairs = [(DEVICE,n) for n in names]
        props = await self.agents.refresh(pairs)
        if any(pair not in props for pair in pairs):
            raise AinError('Scheduler Agent non rilevato o risposta incompleta')
        return {n:props[DEVICE,n] for n in names}

    async def write(self, name, key, value):
        kind = 'newSwitchVector' if isinstance(value,bool) else 'newTextVector'
        vector = dict(device=DEVICE, name=name, items=[dict(name=key,value=value)])
        if not await asyncio.to_thread(self.agents.client.send, {kind:vector}):
            raise AinError('Invio allo Scheduler Agent non confermato')

    async def check_queue(self, count):
        p = await self.snapshot(START, TASKS, HOOKS, ROLES, CURRENT, ADD)
        if p[START].get('state') != 'Ok' or values(p[CURRENT]).get('STATE') != 'IDLE':
            raise AinError('Scheduler INDIGO già attivo o non pronto')
        if any(values(p[HOOKS]).values()):
            raise AinError('Controlla gli hook dello Scheduler in AIN')
        for role in ['Scripting','Imager'] + (['Mount'] if self.uses_mount else []):
            if values(p[ROLES]).get(role.upper()) != role+' Agent':
                raise AinError("Controlla l'agent in AIN · " + role)
        ids = set(values(p[TASKS])) - {'HEADER'}
        if len(ids) != count or not all(i.isdigit() for i in ids):
            raise AinError('INDIGO queue not empty or modified. Check the Tasks in AIN')
        if ids:
            props = await self.snapshot(*(PREFIX+'TASK_'+i for i in ids))
            if sorted(str(values(v).get('TASK','')).strip() for v in props.values()) != sorted(self.scripts[:count]):
                raise AinError('Unexpected Task content in AIN')
        self.ids = ids

    async def start(self, ready):
        await self.check_queue(0)
        await self.prepare(ready, native=True)
        for index, script in enumerate(self.scripts):
            await ready()
            await self.check_queue(index)
            await self.write(ADD,'TASK',script)
            for _ in range(40):
                p = await self.snapshot(TASKS, ADD)
                if p[ADD].get('state') == 'Alert':
                    raise AinError('Task refused by INDIGO. Check the queue in AIN')
                if len(set(values(p[TASKS])) - {'HEADER'}) == index+1:
                    break
                await asyncio.sleep(.1)
            else:
                raise AinError('Loading not confirmed. Check the queue in AIN')
        await self.check_queue(len(self.scripts))
        await ready()
        self.sent = True
        await self.write(START, 'START', True)
        self.started = True

    def progress(self):
        return self.last

    async def read_progress(self, *, force=False):
        p = await self.snapshot(TASKS, START, STATE, CURRENT, PROGRESS)
        if set(values(p[TASKS])) - {'HEADER'} != self.ids:
            raise AinError('INDIGO queue modified during the session')
        stats, cur = values(p[STATE]), values(p[CURRENT])
        done, total = stats.get('DONE'), len(self.ids)
        if stats.get('TOTAL') != total or done is None or stats.get('FAILED') != 0:
            raise AinError('Task failed, expired or unexpected INDIGO count')
        finished = cur.get('STATE') == 'IDLE' and p[START].get('state') == 'Ok' and done == total
        if not finished and (p[START].get('state') != 'Busy' or cur.get('STATE') == 'IDLE'):
            raise AinError('Scheduler stopped before completion')
        pct = values(p[PROGRESS]).get('PROGRESS', 0) if cur.get('STATE') == 'RUNNING' else 0
        self.fraction = min(1, (done + max(0, min(pct, 100))/100) / total)
        self.last = finished, ' · '.join(filter(None,[f'Task {int(done)}/{total}',cur.get('STATE'),cur.get('CURRENT'),cur.get('REASON')]))
        return self.last

    async def control(self, abort=False, pause=False):
        if not self.sent or (not abort and self.paused == pause):
            return
        p = await self.snapshot(START, TASKS)
        if p[START].get('state') != 'Busy':
            return
        if set(values(p[TASKS])) - {'HEADER'} != self.ids:
            raise AinError('Different queue, check INDIGO Scheduler')
        if abort:
            await self.write('AGENT_ABORT_PROCESS','ABORT',True)
            for _ in range(30):
                if (await self.snapshot(START))[START].get('state') != 'Busy':
                    return
                await asyncio.sleep(.1)
            raise AinError('Scheduler stop not confirmed')
        await self.write('AGENT_PAUSE_PROCESS','PAUSE_WAIT',pause)
        for _ in range(10):
            ack = await self.snapshot('AGENT_PAUSE_PROCESS', START)
            if (ack[START].get('state') != 'Busy' or
                    values(ack['AGENT_PAUSE_PROCESS']).get('PAUSE_WAIT') is pause):
                self.paused = pause
                return
            await asyncio.sleep(.1)
        raise AinError('Pause change not confirmed by the Scheduler')
