"""Ain photographic sequences. Never evaluate uploaded JavaScript.
Only the literal-only subset of the Ain sequence builder listed in
SIGNATURES is accepted: no arbitrary calls, expressions or paths."""
import asyncio
from functools import lru_cache
import json
import logging
import math
from pathlib import Path
import re
import uuid
import zlib

AGENT = "Scripting Agent"
RUN = "AGENT_SCRIPTING_RUN_SCRIPT"
STATE = "SEQUENCE_STATE"
NAME = "SEQUENCE_NAME"
FAILURE = "SEQUENCE_FAILURE"


class AinError(Exception):
    pass


MOUNT_METHODS = {
    "unpark": "", "park": "", "enable_tracking": "", "disable_tracking": "",
    "slew": "nn", "precise_goto": "nnn",
}
SIGNATURES = {
    **MOUNT_METHODS,
    "enable_cooler": "n", "disable_cooler": "", "select_filter": "s",
    "set_object_name": "s", "select_frame_type": "s", "select_image_format": "s",
    "select_camera_mode": "s", "set_gain": "n", "set_offset": "n", "set_gamma": "n",
    "set_frame": "iiii", "reset_frame": "", "wait": "n", "capture_batch": "in",
    "enable_verbose": "", "disable_verbose": "", "abort_on_failure": "",
}


def compile_ain(item, tag):
    """Validate and rebuild the script with a unique name visible through
    SEQUENCE_NAME; the tag identifies this run against INDIGO telemetry."""
    if not re.fullmatch(r'[^/\\\x00-\x1f]{1,120}\.js', item.filename, re.I):
        raise ValueError("Nome del file .js non valido")
    if len(item.source.encode()) > 65536:
        raise ValueError("Il file INDIGO supera 64 KiB")
    lines = [s.strip() for s in item.source.lstrip('\ufeff').splitlines()
             if s.strip() and not s.strip().startswith('//')]
    if (len(lines) < 3 or len(lines) > 502 or
            not re.fullmatch(r'(?:var|const|let)\s+sequence\s*=\s*new Sequence\(\);', lines[0])
            or lines[-1] != 'sequence.start();'):
        raise ValueError("Serve un file Ain con new Sequence() e sequence.start(), un'istruzione per riga")
    out = ['(function(){', 'if(indigo_sequencer.sequence != null || '
           '(typeof indigo_sequencer_owner !== "undefined" && indigo_sequencer_owner != null)) '
           'throw new Error("Sequencer busy");', f'var sequence=new Sequence("{tag}");']
    for line in lines[1:-1]:
        match = re.fullmatch(r'sequence\.([a-z_]+)\((.*)\);', line)
        if not match or match[1] not in SIGNATURES:
            raise ValueError("Istruzione Ain non supportata: " + line[:60])
        method = match[1]
        try:
            args = json.loads('[' + match[2] + ']')
        except (ValueError, RecursionError):
            raise ValueError("Parametri non validi: " + method) from None
        signature = SIGNATURES[method]
        valid = len(args) == len(signature)
        for arg, kind in zip(args, signature):
            if kind == 's':
                valid &= isinstance(arg, str) and bool(re.fullmatch(r'[\w .#+():,%@-]{1,120}', arg))
            else:
                valid &= type(arg) in (float, int) and abs(arg) <= 1000000 and math.isfinite(arg)
                if kind == 'i':
                    valid &= type(arg) is int and arg >= 0
        if not valid or (method == 'capture_batch' and min(args) <= 0) or (method == 'wait' and args[0] < 0):
            raise ValueError("Parametri non validi: " + method)
        if method in ("slew", "precise_goto"):
            ra, dec = args[-2:]
            if not (0 <= ra < 24 and -90 <= dec <= 90):
                raise ValueError("Coordinate Ain non valide: RA in ore [0,24), DEC in gradi [-90,90]")
            if method == "precise_goto" and args[0] <= 0:
                raise ValueError("Precise Goto richiede un'esposizione positiva")
        out.append(f'sequence.{method}({json.dumps(args,allow_nan=False)[1:-1]});')
    return '\n'.join(out + ['sequence.start();', '})();'])


@lru_cache(maxsize=1)
def runtime():
    """Load the local Ain installation's own Qt resource, never from a macro."""
    path = Path('/usr/bin/ain_imager')
    if path.is_file():
        data = path.read_bytes()
        for match in re.finditer(b'x[\x01\x9c\xda\x5e]', data):
            i = match.start()
            size = int.from_bytes(data[i-4:i], 'big')
            if not 10000 < size < 2000000:
                continue
            try:
                js = zlib.decompressobj().decompress(data[i:i+size], size)
            except zlib.error:
                continue
            if len(js) == size and b'Sequence.prototype.capture_batch' in js and b'SEQUENCE_STATE' in js:
                return js.decode()
    raise AinError("Sequencer.js mancante. Inizializza il Sequencer Ain sullo Scripting Agent.")


def values(prop):
    return {i['name']: i.get('value') for i in prop.get('items', [])}


class Session:
    def __init__(self, agents, item):
        self.agents = agents
        self.item = item
        self.methods = set(re.findall(r"^sequence\.([a-z_]+)\(", compile_ain(item, "check"), re.M))
        self.uses_mount = bool(self.methods & MOUNT_METHODS.keys())
        self.uses_camera = "precise_goto" in self.methods or bool(self.methods - MOUNT_METHODS.keys() - {
            "start", "wait", "enable_verbose", "disable_verbose", "abort_on_failure"})
        self.tag = 'CRaC-' + uuid.uuid4().hex
        self.started = False
        self.fraction = None
        self.sent = False
        self.paused = False

    def get(self, name):
        return self.agents.get(AGENT, name)

    def owned(self):
        return values(self.get(NAME)).get('NAME') == self.tag

    async def send(self, kind, name, key, value):
        vector = dict(device=AGENT, name=name, items=[dict(name=key, value=value)])
        if not await asyncio.to_thread(self.agents.client.send, {kind:vector}):
            raise AinError("Invio allo Scripting Agent fallito")

    async def check_solver(self):
        names = ('Platesolver Agent', 'Astrometry Agent', 'ASTAP Agent')
        pairs = [(d, n) for d in names for n in ('AGENT_START_PROCESS','FILTER_RELATED_AGENT_LIST')]
        data = await self.agents.refresh(pairs)
        candidates = [d for d in names if 'PRECISE_GOTO' in values(data.get((d,'AGENT_START_PROCESS'), {}))]
        if len(candidates) != 1:
            raise AinError('Precise Goto richiede esattamente un solver INDIGO locale disponibile')
        solver = candidates[0]
        if data[solver,'AGENT_START_PROCESS'].get('state') not in ('Ok','Idle'):
            raise AinError(f'{solver} occupato o in errore')
        related = values(data.get((solver,'FILTER_RELATED_AGENT_LIST'), {}))
        for agent in ('Mount Agent','Imager Agent'):
            if related.get(agent) is not True:
                raise AinError(f'Precise Goto: connetti {agent} a {solver} in Related Agents')

    async def start(self, ready):
        script = compile_ain(self.item, self.tag)
        await self.prepare(script, ready)
        await self.launch(script)

    async def prepare(self, script, ready, *, native=False):
        required = [('camera', 'FILTER_CCD_LIST')] if self.uses_camera else []
        if 'sequence.select_filter(' in script:
            required.append(('filterwheel', 'FILTER_WHEEL_LIST'))
        extra = []
        if self.uses_mount:
            extra = [('Mount Agent', 'FILTER_MOUNT_LIST'), ('Mount Agent', 'AGENT_START_PROCESS'),
                     (self.agents.mount_name, 'CONNECTION')]
        props = await self.agents.refresh([*extra,
            (AGENT, RUN), (AGENT, STATE), ('Imager Agent', 'AGENT_START_PROCESS'),
            *(('Imager Agent', name) for _, name in required)
        ])
        if (AGENT,RUN) not in props:
            raise AinError('Scripting Agent non rilevato')
        if props[AGENT,RUN].get('state') == 'Busy':
            raise AinError('Scripting Agent occupato')
        if self.uses_camera and props.get(('Imager Agent','AGENT_START_PROCESS'),{}).get('state') not in ('Ok','Idle'):
            raise AinError('Imager Agent occupato o non disponibile')
        for role, prop in required:
            listing = props.get(('Imager Agent', prop), {})
            selected = [k for k, v in values(listing).items() if v is True and k != 'NONE']
            if listing.get('state') != 'Ok' or len(selected) != 1:
                raise AinError(f'Connetti il dispositivo in Imager Agent · {prop}')
            expected = self.agents.names.get(role)
            if expected and selected != [expected]:
                raise AinError(f'Imager Agent · atteso {expected}, selezionato {selected[0]}')
        if 'precise_goto' in self.methods:
            await self.check_solver()
        if not native and (AGENT,STATE) not in props:
            lib = await asyncio.to_thread(runtime)
            await ready()
            await self.send('newTextVector',RUN,'SCRIPT',lib)
            for _ in range(100):
                if self.get(STATE):
                    break
                await asyncio.sleep(.05)
        if (not native or self.get(STATE)) and self.get(STATE).get('state') not in ('Idle','Ok','Alert'):
            raise AinError('Sequencer occupato o non inizializzato')
        await ready()
        if self.uses_mount:
            fresh = await self.agents.refresh(extra)
            mount = fresh.get(('Mount Agent', 'FILTER_MOUNT_LIST'), {})
            connection = fresh.get((self.agents.mount_name, 'CONNECTION'), {})
            process = fresh.get(('Mount Agent', 'AGENT_START_PROCESS'), {})
            if (mount.get('state') != 'Ok' or connection.get('state') != 'Ok'
                    or [k for k,v in values(mount).items() if v is True] != [self.agents.mount_name]
                    or values(connection).get('CONNECTED') is not True):
                raise AinError('Controlla la montatura connessa al Mount Agent')
            if process.get('state') not in ('Ok','Idle') or any(values(process).values()):
                raise AinError('Mount Agent occupato o non disponibile')
            await ready()

    async def launch(self, script):
        self.sent = True
        previous = self.get(RUN)
        await self.send('newTextVector',RUN,'SCRIPT',script)
        for _ in range(100):
            if self.owned():
                self.started = True
                return
            if self.get(RUN) is not previous and self.get(RUN).get('state') == 'Alert':
                break
            await asyncio.sleep(.05)
        raise AinError("Lancio non confermato. Controlla Ain prima di riprovare")

    def progress(self):
        state = self.get(STATE)
        name = values(self.get(NAME)).get('NAME')
        if not name:
            raise AinError("Nome della sequenza mancante (SEQUENCE_NAME)")
        if name != self.tag:
            raise AinError("Lo Scripting Agent riporta una sequenza diversa")
        if not state:
            raise AinError("Stato della sequenza mancante (SEQUENCE_STATE)")
        data = values(state)
        if state.get('state') == 'Alert':
            raise AinError(values(self.get(FAILURE)).get('MESSAGE') or 'Sequenza interrotta da INDIGO')
        if state.get('state') not in ('Busy','Ok'):
            raise AinError('Stato del Sequencer incerto')
        completed = state['state'] == 'Ok'
        if completed and (not data.get('PROGRESS_TOTAL') or data.get('PROGRESS') != data['PROGRESS_TOTAL']):
            raise AinError('Progresso finale non confermato da INDIGO')
        if data.get('PROGRESS_TOTAL', 0) > 0:
            self.fraction = min(1, max(0, data.get('PROGRESS', 0) / data['PROGRESS_TOTAL']))
        detail = (f"{self.item.filename} · {data.get('PROGRESS',0)}/{data.get('PROGRESS_TOTAL',0)}"
                  f" · Exposure {data.get('EXPOSURE',0)}/{data.get('EXPOSURE_TOTAL',0)} s")
        return completed, detail

    async def control(self, abort=False, pause=False):
        if not self.sent or not self.owned() or self.get(STATE).get('state') != 'Busy':
            return
        if abort:
            await self.send('newSwitchVector','AGENT_ABORT_PROCESS','ABORT',True)
            for _ in range(40):
                if self.owned() and self.get(STATE).get('state') in ('Alert', 'Ok'):
                    return
                await asyncio.sleep(.05)
            raise AinError('INDIGO stop not confirmed')
        elif self.paused != pause:
            await self.send('newSwitchVector','AGENT_PAUSE_PROCESS','PAUSE_WAIT',pause)
            self.paused = pause

    async def read_progress(self, *, force=False):
        """Recover missing telemetry by enumeration only. Never replay a script."""
        if (force or not self.owned() or not self.get(STATE)
                or self.agents.client.seconds_since_last_message(AGENT) > 10):
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(.2 * attempt)
                data = await self.agents.refresh([(AGENT, NAME), (AGENT, STATE)])
                name = values(data.get((AGENT, NAME), {})).get('NAME')
                state = data.get((AGENT, STATE), {})
                if name == self.tag and state and self.owned() and self.get(STATE):
                    self.started = True
                    break
                logging.getLogger(__name__).warning(
                    "Ain check %s: expected=%s received=%.80r state=%s",
                    attempt + 1, self.tag, name, state.get('state'))
                if name and name != self.tag:
                    raise AinError("Lo Scripting Agent riporta una sequenza diversa")
            else:
                missing = [key for key, value in ((NAME, name), (STATE, state)) if not value]
                raise AinError("Conferma INDIGO mancante: " + (", ".join(missing) or "inconsistent data"))
        return self.progress()
