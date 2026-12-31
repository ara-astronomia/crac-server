# Piano — #111 Le tende non lasciano traccia nei log

Branch: `wip/111-curtains-log` (da `origin/main`). Worktree:
`/home/alessio/workspace/crac-wt-111`.

## 1. Punto di partenza

Il commit `6bcee8d` (#91, chiusa il 09/09/2026) ha gia' portato
`StatusLogger` alle tende, ma solo in parte: `get_status()` registra
`CURTAIN_ERROR` per esclusione con `state_not_recognized` e il rientro. Resta
fuori tutto il resto, ed e' quello che la #111 chiede.

## 2. Cosa manca

- `CURTAIN_DANGER`: prima condizione di `get_status()`, oggi registrata senza
  causa, cioe' muta. E' la condizione che fa alzare il telefono.
- Inizio e fine del movimento a INFO, con orientamento e step: `move()`,
  `bring_down()` (via `disable()`), e gli arrivi a bersaglio/finecorsa.
- `enable()` / `disable()`: l'operatore vede solo la riga di crac-cloud
  ("Curtains action requested"); il server non conferma nulla.

## 3. Verifiche fatte

| verifica | risultato |
|---|---|
| StatusLogger | gia' in `curtains.py:29`, usato solo per `CURTAIN_ERROR` |
| chi chiama `disable()` | l'operatore (handler) e le disattivazioni automatiche (tetto, telescopio, meteo) a ogni poll |
| cause esistenti | `device_unreachable`, `movement_not_confirmed`, `sensors_inconsistent`, `blocked_by_safety`, `state_not_recognized`, `unexpected_failure`; nessuna dice "encoder oltre lo step di sicurezza" |
| vocabolario in crac-protobuf | non ancora congelato (l'enum del contratto e' crac-protobuf#27, aperta): aggiungere una costante in `status_log.py` e' la prassi gia' usata da #91 |
| config | nessuna chiave nuova serve |

## 4. Implementazione

- `status_log.py`: nuova causa `SAFETY_STEP_EXCEEDED = "safety_step_exceeded"`.
- `curtains.py`, `get_status()`:
  - `CURTAIN_DANGER` registrato con `SAFETY_STEP_EXCEEDED` e i passi letti
    (`steps=... safety_step=...`); il rientro esce gratis dal `record()`
    senza causa, come per gli altri componenti.
  - il detail di `CURTAIN_ERROR` guadagna gli step letti.
- `curtains.py`, movimento e motore, prefisso `[ORIENTAMENTO]` come fa
  `StatusLogger` per le transizioni:
  - `_start()`: `[%s] moving up|down towards step X, from step Y` a INFO.
  - `_stop()`: `[%s] stopped at step X, target Y` a INFO, solo se il motore
    girava (copre arrivo a bersaglio, finecorsa, sosta di inversione).
  - `enable()`: `[%s] motor enabled` a INFO.
  - `_disable_motor()`: `[%s] motor disabled` a INFO, solo quando il pin
    enable si spegne davvero: le disattivazioni automatiche chiamano
    `disable()` a ogni poll e una tende gia' spenta non deve scrivere una
    riga per poll.
- Rimossi i `logger.debug` che le nuove righe INFO rendono duplicati
  (from/to in `move()`, stopped-at in `_on_rotation`).

I log vivono solo in metodi che non prendono il lock da soli ma sono chiamati
con il lock gia' preso (metodi pubblici e callback GPIO): `logger.info` non
dorme, quindi nessun nuovo vincolo sul lock di `Curtain` e sul thread di
lgpio.

## 5. Test

In `tests/component/curtains/test_curtains_status_logging.py`, stessi
pattern della suite esistente (assertLogs, pin factory mock):

1. DANGER: un solo ERROR con orientamento, causa e step letti; la lettura
   ripetuta non aggiunge righe (dedup).
2. Rientro dal DANGER: un INFO `recovered`.
3. Movimento `move()`: due INFO (start con orientamento/verso/step, stop con
   step raggiunto).
4. `disable()`: INFO di discesa, di arrivo sul finecorsa e di motore
   spento; il `disable()` ripetuto (poll automatico) non logga.
5. `enable()`: un INFO di motore acceso.
6. Non-happy: `move()` a motore spento non logga niente a INFO.

## 6. Fuori perimetro

- Nessuna modifica a `logging.conf`: `INFO` e' gia' il livello di root.
- Nessuna chiave di config nuova.
- Le righe di crac-cloud restano le sue: qui si logga cosa ha fatto il
  server.
