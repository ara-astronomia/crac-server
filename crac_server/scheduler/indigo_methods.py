"""Shared INDIGO call catalog and restricted compiler. Never evaluate input."""
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import json
import re
from typing import NamedTuple


INDIGO_VERSION = '3.0-13'

MAX_SOURCE_BYTES = 64 * 1024
MAX_EXPANDED_BYTES = 64 * 1024
MAX_EXPANDED_CALLS = 500
START_CALL = 'sequence.start();'
RA_TOKEN = 'scheduler_task.ra'
DEC_TOKEN = 'scheduler_task.dec'
TARGET = RA_TOKEN + ', ' + DEC_TOKEN


class Status(StrEnum):
    SUPPORTED = 'supportata'
    STRUCTURAL = 'gestita dal parser'
    PENDING = 'da implementare'
    EXCLUDED = 'esclusa'
    INTERNAL = 'interna'


@dataclass(frozen=True)
class Method:
    """Signatures use n for number, i for nonnegative integer and s for
    safe text."""
    parameters: str
    signature: str | None
    status: Status = Status.SUPPORTED
    reason: str = ''
    mount: bool = False
    camera: bool = False
    focuser: bool = False
    wheel: bool = False
    solver: bool = False
    coordinates: bool = False
    task: bool = True

    def __post_init__(self):
        if (self.status == Status.SUPPORTED) != (self.signature is not None):
            raise ValueError('Signature incompatible with method status')
        blocked = self.status != Status.SUPPORTED or not self.task
        if blocked and not self.reason:
            raise ValueError('Missing reason for method')
        known = set('nis')
        if self.signature is not None and not set(self.signature) <= known:
            raise ValueError('Invalid signature characters')
        if self.coordinates and not (self.signature or '').endswith('nn'):
            raise ValueError('Coordinates need a signature ending in nn')


FLOW = 'Da verificare il flusso di esecuzione e il ripristino dello stato.'
CODE = 'Esecuzione di codice arbitrario esclusa.'
MESSAGE = 'Da validare il contenuto dei messaggi.'
CONFIG = 'Configurazione e driver riservati alla gestione del server.'
SELECT = 'La selezione dei dispositivi deve rispettare i controlli di CRAC.'
CAMERA = 'Da verificare le opzioni supportate dalla camera.'
GUIDE = 'Mancano i controlli sul Guider Agent.'
FLIP = 'Da coordinare con i limiti di movimento e il solver.'
FILTER = 'Da verificare gli offset di ruota e focheggiatore.'
FITS = 'Da validare chiavi e valori FITS.'
PATHS = 'Percorsi e nomi dei file sono gestiti dal server.'
STREAM = 'Da verificare il ciclo di acquisizione e arresto.'
FOCUS = ('Da verificare modalità, limiti e gestione degli errori '
         'del focheggiatore.')
MOUNT = 'Da verificare i limiti di movimento e inseguimento.'
DOME = 'Movimenti e apertura della cupola riservati ai controlli di CRAC.'
LIMITS = 'La sequenza non può modificare i limiti di sicurezza.'
ROTATOR = 'Da verificare il rotatore e i limiti di movimento.'
JOYSTICK = 'Controllo manuale escluso durante la sequenza.'
GPS = 'Mancano i controlli sul GPS e sui tempi di attesa.'
SOLVER = 'Da verificare solver, filtri e sincronizzazione della montatura.'
INTERNAL_REASON = 'Metodo ausiliario del sequencer.'

METHODS = {
    'enable_reset_loop_content_state': Method('', None, Status.PENDING, FLOW),
    'disable_reset_loop_content_state': Method('', None, Status.PENDING, FLOW),
    'repeat': Method(
        'count, block', None, Status.STRUCTURAL,
        'Un livello di ripetizione, massimo 500 istruzioni espanse.'),
    'enable_verbose': Method('', ''),
    'disable_verbose': Method('', ''),
    'recovery_point': Method('', None, Status.PENDING, FLOW),
    'wait': Method('delay', 'n'),
    'wait_until': Method(
        'time', 's',
        reason='Solo data e ora UTC nel formato YYYY-MM-DD HH:MM:SS.'),
    'continue_on_failure': Method('', None, Status.PENDING, FLOW),
    'recover_on_failure': Method('', None, Status.PENDING, FLOW),
    'abort_on_failure': Method('', ''),
    'break_at': Method('time', None, Status.PENDING, FLOW),
    'break_at_ha': Method('limit', None, Status.PENDING, FLOW),
    'wait_until_solar_altitude_below': Method(
        'limit', None, Status.PENDING, FLOW),
    'wait_until_target_altitude_above': Method(
        'limit, ra, dec', None, Status.PENDING, FLOW),
    'break_if_solar_altitude_above': Method(
        'limit', None, Status.PENDING, FLOW),
    'break_if_target_altitude_below': Method(
        'limit, ra, dec', None, Status.PENDING, FLOW),
    'resume_point': Method('', None, Status.PENDING, FLOW),
    'evaluate': Method('code', None, Status.EXCLUDED, CODE),
    'send_message': Method('message', None, Status.PENDING, MESSAGE),
    'load_config': Method('name', None, Status.EXCLUDED, CONFIG),
    'load_driver': Method('name', None, Status.EXCLUDED, CONFIG),
    'unload_driver': Method('name', None, Status.EXCLUDED, CONFIG),
    'select_imager_agent': Method('agent', None, Status.EXCLUDED, SELECT),
    'select_mount_agent': Method('agent', None, Status.EXCLUDED, SELECT),
    'select_guider_agent': Method('agent', None, Status.EXCLUDED, SELECT),
    'select_solver_agent': Method('agent', None, Status.EXCLUDED, SELECT),
    'select_imager_camera': Method('camera', None, Status.EXCLUDED, SELECT),
    'select_filter_wheel': Method('wheel', None, Status.EXCLUDED, SELECT),
    'select_focuser': Method('focuser', None, Status.EXCLUDED, SELECT),
    'select_rotator': Method('rotator', None, Status.EXCLUDED, SELECT),
    'select_mount': Method('mount', None, Status.EXCLUDED, SELECT),
    'select_dome': Method('dome', None, Status.EXCLUDED, SELECT),
    'select_gps': Method('gps', None, Status.EXCLUDED, SELECT),
    'select_guider_camera': Method('camera', None, Status.EXCLUDED, SELECT),
    'select_guider': Method('guider', None, Status.EXCLUDED, SELECT),
    'select_frame_type': Method('type', 's', camera=True),
    'select_image_format': Method('format', 's', camera=True),
    'set_frame': Method('left, top, width, height', 'iiii', camera=True),
    'reset_frame': Method('', '', camera=True),
    'select_camera_mode': Method('mode', 's', camera=True),
    'set_gain': Method('value', 'n', camera=True),
    'set_offset': Method('value', 'n', camera=True),
    'set_gamma': Method('value', 'n', camera=True),
    'select_program': Method('program', None, Status.PENDING, CAMERA),
    'select_aperture': Method('aperture', None, Status.PENDING, CAMERA),
    'select_shutter': Method('shutter', None, Status.PENDING, CAMERA),
    'select_iso': Method('iso', None, Status.PENDING, CAMERA),
    'enable_cooler': Method('temperature', 'n', camera=True),
    'disable_cooler': Method('', '', camera=True),
    'enable_dithering': Method(
        'amount, time_limit, skip_frames', None, Status.PENDING, GUIDE),
    'disable_dithering': Method('', None, Status.PENDING, GUIDE),
    'enable_meridian_flip': Method(
        'use_solver, time', None, Status.PENDING, FLIP),
    'disable_meridian_flip': Method('', None, Status.PENDING, FLIP),
    'enable_filter_offsets': Method('', None, Status.PENDING, FILTER),
    'disable_filter_offsets': Method('', None, Status.PENDING, FILTER),
    'set_fits_header': Method('keyword, value', None, Status.PENDING, FITS),
    'remove_fits_header': Method('keyword', None, Status.PENDING, FITS),
    'select_filter': Method('filter', 's', camera=True, wheel=True),
    'set_directory': Method('directory', None, Status.EXCLUDED, PATHS),
    'set_subdirectory': Method('template', None, Status.EXCLUDED, PATHS),
    'set_file_template': Method('template', None, Status.EXCLUDED, PATHS),
    'set_object_name': Method('name', 's', camera=True),
    'start_preview': Method('exposure', None, Status.PENDING, STREAM),
    'stop_preview': Method('', None, Status.PENDING, STREAM),
    'capture_batch': Method(
        'p1, p2, p3', 'in', camera=True,
        reason='Solo conteggio ed esposizione, senza modello del nome file.'),
    'capture_stream': Method('p1, p2, p3', None, Status.PENDING, STREAM),
    'set_manual_focuser_mode': Method('', None, Status.PENDING, FOCUS),
    'set_automatic_focuser_mode': Method('', None, Status.PENDING, FOCUS),
    'focus': Method('exposure', 'n', camera=True, focuser=True),
    'focus_ignore_failure': Method('exposure', None, Status.PENDING, FOCUS),
    'clear_focuser_selection': Method('', None, Status.PENDING, FOCUS),
    'set_focuser_position': Method('position', None, Status.PENDING, FOCUS),
    'slew': Method('ra, dec', 'nn', mount=True, coordinates=True),
    'park': Method(
        '', '', mount=True, task=False,
        reason='Parcheggio ammesso solo nelle sequenze Ain.'),
    'unpark': Method('', '', mount=True),
    'home': Method('', None, Status.PENDING, MOUNT),
    'enable_tracking': Method('', '', mount=True),
    'disable_tracking': Method('', '', mount=True),
    'set_track_rate': Method('rate', None, Status.PENDING, MOUNT),
    'set_track_rate_offset': Method('ra, dec', None, Status.PENDING, MOUNT),
    'reset_track_rate_offset': Method('', None, Status.PENDING, MOUNT),
    'set_object_motion': Method(
        'ra_rate, dec_rate, unit', None, Status.PENDING, MOUNT),
    'dome_slew': Method('az', None, Status.EXCLUDED, DOME),
    'dome_park': Method('', None, Status.EXCLUDED, DOME),
    'dome_unpark': Method('', None, Status.EXCLUDED, DOME),
    'dome_open': Method('', None, Status.EXCLUDED, DOME),
    'dome_close': Method('', None, Status.EXCLUDED, DOME),
    'enable_ha_limit': Method('', None, Status.EXCLUDED, LIMITS),
    'disable_ha_limit': Method('', None, Status.EXCLUDED, LIMITS),
    'enable_time_limit': Method('', None, Status.EXCLUDED, LIMITS),
    'disable_time_limit': Method('', None, Status.EXCLUDED, LIMITS),
    'enable_dome_slaving': Method('', None, Status.EXCLUDED, DOME),
    'disable_dome_slaving': Method('', None, Status.EXCLUDED, DOME),
    'make_dome_slaving_persistent': Method('', None, Status.EXCLUDED, DOME),
    'make_dome_slaving_not_persistent': Method(
        '', None, Status.EXCLUDED, DOME),
    'enable_field_derotation': Method('', None, Status.PENDING, ROTATOR),
    'disable_field_derotation': Method('', None, Status.PENDING, ROTATOR),
    'make_field_derotation_persistent': Method(
        '', None, Status.PENDING, ROTATOR),
    'make_field_derotation_not_persistent': Method(
        '', None, Status.PENDING, ROTATOR),
    'enable_joystick_control': Method('', None, Status.EXCLUDED, JOYSTICK),
    'disable_joystick_control': Method('', None, Status.EXCLUDED, JOYSTICK),
    'wait_for_gps': Method('', None, Status.PENDING, GPS),
    'calibrate_guiding': Method('exposure, step', None, Status.PENDING, GUIDE),
    'start_guiding': Method('exposure', None, Status.PENDING, GUIDE),
    'start_guiding_exposure': Method('exposure', None, Status.PENDING, GUIDE),
    'stop_guiding': Method('', None, Status.PENDING, GUIDE),
    'clear_guider_selection': Method('', None, Status.PENDING, GUIDE),
    'sync_center': Method('exposure', None, Status.PENDING, SOLVER),
    'set_solver_filter': Method('filter', None, Status.PENDING, SOLVER),
    'precise_goto': Method(
        'exposure, ra, dec', 'nnn', mount=True, camera=True, solver=True,
        coordinates=True),
    'set_rotator_angle': Method('value', None, Status.PENDING, ROTATOR),
    'estimate': Method('', None, Status.INTERNAL, INTERNAL_REASON),
    'check_defaults': Method('', None, Status.INTERNAL, INTERNAL_REASON),
    'prepend_defaults': Method(
        'defaults', None, Status.INTERNAL, INTERNAL_REASON),
    'start': Method(
        'imager_agent, mount_agent, guider_agent', None, Status.STRUCTURAL,
        'Solo sequence.start() alla fine della sequenza.'),
}


def requirements(script):
    """Read only canonical calls emitted by the compiler."""
    found = re.findall(r'^sequence\.([a-z_]+)\(', script, re.M)
    return {METHODS[name] for name in found
            if METHODS[name].status != Status.STRUCTURAL}


class DeviceFlags(NamedTuple):
    mount: bool
    camera: bool
    focuser: bool
    wheel: bool
    solver: bool


def flags_for(reqs):
    """Device usage flags derived from a set of catalog methods."""
    flags = (any(getattr(m, f) for m in reqs) for f in DeviceFlags._fields)
    return DeviceFlags(*flags)


def valid_indigo_filename(filename, extension):
    """Match the INDIGO file name policy for the given extension."""
    pattern = r'[^/\\\x00-\x1f]{1,120}\.' + extension
    return re.fullmatch(pattern, filename, re.I)


def _valid(value, kind):
    if kind == 's':
        return isinstance(value, str) and re.fullmatch(
            r'[\w .#+():,%@-]{1,120}', value)
    if kind == 'i':
        return type(value) is int and 0 <= value <= 1000000
    return (kind == 'n' and type(value) in (float, int)
            and abs(value) <= 1000000)


def _arguments(name, spec, raw, target, bias):
    tokens = rf'{re.escape(RA_TOKEN)}\s*,\s*{re.escape(DEC_TOKEN)}'
    dynamic = spec.coordinates and target and re.fullmatch(
        rf'(?:(.+),\s*)?{tokens}\s*', raw)
    signature = spec.signature
    if dynamic:
        raw = dynamic[1] or ''
        signature = signature[:-2]
    error = f'Parametri non validi: {name}'
    if spec.reason:
        error += f'. {spec.reason}'
    try:
        args = json.loads('[' + raw + ']')
    except (ValueError, RecursionError):
        raise ValueError(error) from None
    if len(args) != len(signature) or not all(
            _valid(v, k) for v, k in zip(args, signature)):
        raise ValueError(error)
    if name == 'capture_batch' and (
            not args[0] or args[1] < 0 or (args[1] == 0 and not bias)):
        raise ValueError(error)
    if name == 'wait' and args[0] < 0:
        raise ValueError(error)
    if name == 'wait_until':
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', args[0]):
            raise ValueError(error)
        try:
            datetime.strptime(args[0], '%Y-%m-%d %H:%M:%S')
        except ValueError:
            raise ValueError(error) from None
    if name in ('focus', 'precise_goto') and args[0] <= 0:
        raise ValueError(error)
    if spec.coordinates and not dynamic:
        ra, dec = args[-2:]
        if not (0 <= ra < 24 and -90 <= dec <= 90):
            raise ValueError(
                'Coordinate non valide: AR in ore [0,24), '
                'DEC in gradi [-90,90]')
    return args, bool(dynamic)


def _expand(lines):
    body = []
    repeat = None
    for line in lines:
        loop = re.fullmatch(
            r'sequence\.repeat\(([1-9]\d{0,2}),\s*function\(\)\s*\{', line)
        if loop and repeat is None:
            repeat = len(body), int(loop[1])
        elif line == '});' and repeat and len(body) > repeat[0]:
            pos, times = repeat
            if pos + times * (len(body) - pos) > MAX_EXPANDED_CALLS:
                raise ValueError('Troppe ripetizioni')
            body.extend(body[pos:] * (times - 1))
            repeat = None
        else:
            body.append(line)
    if not body:
        raise ValueError('Nessuna istruzione prima di sequence.start()')
    if repeat or len(body) > MAX_EXPANDED_CALLS:
        raise ValueError(
            'Blocco repeat incompleto o numero di istruzioni non valido')
    return body


def compile_calls(lines, *, task=False, target=False):
    """Rebuild calls from validated values and fixed coordinate tokens."""
    calls = []
    bias = False
    size = 0
    for line in _expand(lines):
        match = re.fullmatch(r'sequence\.([a-z_]+)\((.*)\);', line)
        spec = METHODS.get(match[1]) if match else None
        unsupported = (not spec or spec.status != Status.SUPPORTED
                       or (task and not spec.task))
        if unsupported:
            kind = 'Task' if task else 'Ain'
            detail = f'. {spec.reason}' if spec and spec.reason else ''
            message = f'Istruzione {kind} non supportata: {line[:60]}{detail}'
            raise ValueError(message)
        name = match[1]
        args, dynamic = _arguments(name, spec, match[2], task and target, bias)
        if name == 'select_frame_type':
            bias = args[0] == 'Bias'
        params = [json.dumps(arg, allow_nan=False) for arg in args]
        if dynamic:
            params.append(TARGET)
        call = f"sequence.{name}({', '.join(params)});"
        size += len(call.encode()) + 1
        if size > MAX_EXPANDED_BYTES:
            raise ValueError('Sequenza espansa oltre 64 KiB')
        calls.append(call)
    return calls
