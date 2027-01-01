# Scheduler CRaC

Il servizio è disattivato per impostazione predefinita: il servizio gRPC
`Scheduler` viene registrato solo se `CRAC_SCHEDULER_ENABLED` vale
`1`/`on`/`true` (vedi `app.py`). In produzione il flag va in `.env` sul Pi
(vedi `.env.example`); nello stack di test (`../crac-test-stack`) è nel
`docker-compose.yml`. Senza il flag crac-cloud risponde 503
"Scheduler non raggiungibile" su ogni `/scheduler/*`. Non usare il profilo
mock in osservatorio.

Il contratto Scheduler è pubblicato in crac-protobuf **0.2.0**: server e
cloud pinnano il tag in `pyproject.toml` (pin e lockfile committati), quindi
non serve alcun workaround PYTHONPATH né moduli rigenerati a mano.

## Funzionamento

- Validate controlla formato, campi, date e ritardi. Start ripete i controlli.
  Ogni comando verifica le condizioni dei dispositivi al momento di eseguirlo.
  La convalida non predice la posizione del telescopio né i tempi di INDIGO.
- Una sola sequenza alla volta. Start riconosce le ultime 128 chiavi di
  idempotenza durante la vita del processo. Current restituisce lo stato
  corrente o l'ultimo esito. Lo stato si perde al riavvio del server.
- Le date sono istanti Unix in millisecondi. I ritardi usano un orologio
  monotono. La pausa sospende i ritardi, le date assolute restano invariate.
  Un orario già trascorso durante una pausa viene superato alla ripresa.
- Una condizione scaduta mette in pausa. Riprendi riprova la condizione dal
  principio. WAIT MANUAL entra subito in pausa e Riprendi conferma il passo.
  Con Nuova transizione occorre prima osservare falso e poi vero.
- Un comando ha un limite di 300 secondi, incluso il tempo in pausa. Un errore
  interrompe la sequenza. Pausa e arresto non invertono movimenti già inviati.
  Durante la sequenza anche in pausa i comandi manuali di scrittura gestiti
  da CRaC sono bloccati. Gli altri client INDIGO restano indipendenti.
- Una segnalazione critica arresta la sequenza. La chiusura di emergenza
  esistente rimane autonoma. Nessuna ripresa automatica dopo l'emergenza.

## Dispositivi

L'apertura richiede condizioni esterne favorevoli. Il tetto richiede le
tende disattivate, posizione aggiornata sotto la soglia configurata e tracking
spento. PARK richiede anche il completamento INDIGO. La posizione Flat può
essere sicura per il tetto senza essere PARK. Prima di prove reali verificare
gli ingombri lungo l'intero percorso, compreso il tracking a tetto chiuso.
Pannello ON attende il tracking. Spegnere il pannello e chiudere il tetto
prima di disconnettere CRaC. Lo spegnimento del telescopio richiede anche
lo specchio chiuso e il polling CRaC terminato.

WAIT INDIGO_DISCONNECTED richiede una conferma esplicita sul bus. Il driver
interno simulator non genera questa conferma. Per provare la chiusura senza
INDIGO escludere solo quella WAIT e mantenere il comando DISCONNECT di CRaC.
Il GPIO mock non simula da solo meteo, copertura e bus INDIGO.

## Test mirati

Dal repository crac-server, dopo `uv sync` (il pin crac-protobuf è già in
`pyproject.toml`, nessun PYTHONPATH serve):

```bash
uv run --frozen python -m unittest discover -s tests -p 'test_scheduler*.py'
```

Per il collaudo completo occorrono le dipendenze del progetto, i driver
registrati e i simulatori esterni. Prima del rilascio aggiornare il tag
crac-protobuf e i lock file dei due progetti.

## Impostazioni INDIGO

GetDevices riporta le liste di Mount Agent, Imager Agent e Guider Agent
tramite getProperties. SaveDevices conserva i nomi esatti in dispositivi.ini
accanto al file restituito da config_path(). Il processo deve poter scrivere
nella directory. In un container montare una directory persistente scrivibile.
Le scelte vanno salvate dalla GUI. Il server le rilegge all'avvio.
Il file iniziale non è necessario. Schema con valori facoltativi vuoti:

```ini
[dispositivi]
camera =
filterwheel =
focuser =

[autoguida]
camera =
guider =
```

La montatura segue [indigo] name nel config.ini originale. Non si caricano
driver e non si inviano token. Gli Agent devono essere accessibili sullo
stesso server e con i nomi standard. La connessione richiede alimentazione
TELE per la montatura, CCD per le altre periferiche. La lista è controllata
per 120 secondi al massimo, la conferma per 140 secondi. Una selezione
esistente coerente è riutilizzata. Il rilascio usa NONE e attende anche
DISCONNECTED sul dispositivo. Per il debug usare indigo-lab/scheduler_devices_test.py
con la libreria INDIGO 3 e i driver dei simulatori installati.

## Estendere le sequenze Ain e i task INDIGO

Entrambi i formati usano `METHODS` in
[`indigo_methods.py`](../crac_server/scheduler/indigo_methods.py).
Per aggiungere una chiamata semplice, verificare la firma in
[Sequencer.js](https://github.com/indigo-astronomy/indigo/blob/3.0-13/indigo_drivers/agent_scripting/library/Sequencer.js)
e registrare un solo `Method`. Ogni carattere corrisponde a un parametro
(`n` numero, `i` intero non negativo, `s` stringa filtrata).
La firma vuota indica una chiamata senza argomenti.

Dichiarare tutti i dispositivi necessari. Ad esempio, `focus` richiede
`camera=True` e `focuser=True`. Aggiungere i vincoli specifici in
`_arguments` e testare entrambi i formati in
`tests/test_scheduler_indigo_methods.py`. Per un nuovo tipo di dispositivo
implementare i controlli in `Session.prepare` prima di abilitare il comando.
Usare `task=False` per limitare una chiamata ai file Ain, come per `park`.

Le coordinate dinamiche sono ammesse solo in presenza di `@target` e
soltanto come coppia finale `scheduler_task.ra, scheduler_task.dec`.
Il compilatore espande un livello di `repeat` fino a 500 istruzioni.
L'esposizione zero richiede una selezione esplicita di `Bias` nello stesso
file. Per `wait_until` usare una data UTC nel formato `YYYY-MM-DD HH:MM:SS`.

Nel catalogo `parameters` riporta i nomi dei parametri INDIGO, mentre
`signature` descrive gli argomenti accettati da CRAC. Per esempio
`capture_batch` dichiara tre parametri in INDIGO e ne accetta due in CRAC.
Una nuova voce da esaminare si registra così nel dizionario.

```python
'new_method': Method('value', None, Status.PENDING, 'Da verificare i limiti del valore.'),
```

Solo `SUPPORTED` abilita la chiamata diretta. `STRUCTURAL` identifica
`repeat` e `start`, gestiti dal parser. Le voci `PENDING`, `EXCLUDED` e
`INTERNAL` restano bloccate con una motivazione. Dopo la revisione
aggiornare `INDIGO_VERSION` e rieseguire i test.
