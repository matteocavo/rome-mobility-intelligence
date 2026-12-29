# Monitoraggio esterno di Persist

Stato: preparato, non attivo. Finché la variabile `RMI_PERSIST_MONITOR_ENABLED` non vale `true`,
l'unica esecuzione possibile è una prova manuale in sola lettura.

## Perché serve

Le email `on_failure` di Databricks partono solo se un run esiste. Dal 27/12/2026 alle 17:28 UTC i
run non vengono più creati, quindi nessuna email ha segnalato il fermo. Questo controllo gira fuori
da Databricks e guarda soltanto il risultato finale: quando è riuscito l'ultimo Persist.

## Come funziona

`.github/workflows/persist-monitor.yml` esegue `scripts/monitor_persist.py`:

- ogni ora, al minuto 27 (UTC);
- alla fine di ogni run Persist su `main` (`workflow_run`), per segnalare subito il ripristino;
- a mano, di default come prova in sola lettura (`dry_run`).

| Situazione | Azione | Notifica |
|---|---|---|
| Ultimo Persist riuscito da non oltre 4 ore | nessuna | no |
| Oltre 4 ore, primo controllo | apre una issue assegnata al proprietario, con menzione | sì |
| Stesso fermo, controlli successivi | nessuna, o aggiorna il testo se cambia la diagnosi | no |
| Persist di nuovo riuscito | commenta con la durata e chiude la issue | sì |
| Run Persist in corso da meno di 30 minuti | rimanda la decisione | no |

Un Persist conta come riuscito solo se lo dimostra la Jobs API: nell'ultimo tentativo del run devono
essere riusciti sia il job `persist` sia lo step `Warm up, require readiness, persist idempotently`.
Un workflow verde con job o step saltato, assente o fallito non vale: non evita l'avviso e non chiude
il fermo. In quel caso il controllo risale ai run precedenti fino all'ultimo valido. Se la Jobs API
non risponde o non elenca alcun job, il controllo fallisce senza modificare le issue. Rinominare il
job o lo step richiede di aggiornare anche lo script; un test lo verifica.

L'età si misura dall'avvio dell'ultimo run riuscito (`run_started_at`), che precede la fine di
poco più di un minuto. Lo stato del fermo è in un commento HTML nella issue: contano solo le issue
create da `github-actions[bot]`. Se la issue viene chiusa a mano durante il fermo, non si riapre; il
ripristino viene comunque segnalato.

Queste issue sono segnalazioni operative, non attività della roadmap: non ricevono milestone né
etichette e non vanno aggiunte al Project.

Il controllo non avvia, ripete o annulla workflow e non contatta Databricks, Warehouse, Neon o
Render. Usa solo il `GITHUB_TOKEN` del job (`contents: read`, `actions: read`, `issues: write`),
senza altri secret. Sui repository pubblici i runner standard sono gratuiti.

## Cosa si può distinguere

| Che cosa risulta su GitHub | Che cosa dice l'avviso |
|---|---|
| Nessun run dopo l'ultimo riuscito | Nessun dispatch ricevuto, causa non nota |
| Ultimo run fallito o scaduto | Persist fallito, con link al run |
| Ultimo run riuscito, ma job o step di persistenza saltato o assente | Persistenza non eseguita, con link al run |
| Ultimo run saltato | Job saltato dalle sue condizioni (`RMI_ORCHESTRATION_ENABLED` o branch) |
| Ultimo run annullato | Persist annullato |
| Run in coda o in corso da oltre 30 minuti | Persist non concluso |
| Run non riuscito, poi oltre 4 ore di silenzio | Entrambe le cose |

**Uno skip atteso non è riconoscibile.** `skipped_stale_source`, run Databricks mai creato, task a
monte fallito e task 14 fallito producono lo stesso effetto: nessun dispatch. L'avviso li elenca
senza scegliere. Per distinguerli servirebbe un segnale inviato dal notebook 14, che è una modifica
alla pipeline e non fa parte di questo lavoro. Anche in quel caso, un run mai creato resterebbe
riconoscibile solo per assenza.

## Limiti

1. **I controlli non saranno davvero orari.** GitHub documenta che `schedule` può subire ritardi e
   che, con carico elevato, alcune esecuzioni vengono scartate. In questo repository è già successo
   in modo marcato, quando Persist usava un cron:

   | Periodo (2026) | Cron | Run avviati / attesi | Intervallo mediano | Massimo |
   |---|---|---|---|---|
   | 27/10 - 08/11 | ogni 30 minuti | 49 / circa 563 | 5,8 h | 15,0 h |
   | 09/11 - 03/12 | ogni 3 ore | 63 / circa 198 | 9,1 h | 26,7 h |

   Con il ritmo del primo periodo, dopo il superamento delle 4 ore l'avviso arriverebbe in
   2,9 ore (mediana), entro 6,2 ore nel 90% dei casi e 15,0 ore al massimo. È una stima su dati
   passati, non una garanzia. Il ripristino invece non dipende dal cron.
2. **Uno skip atteso genera un avviso.** Con un ciclo ogni 3 ore, un solo ciclo saltato porta
   l'intervallo a circa 6 ore, oltre la soglia di 4.
3. **Disattivazione automatica.** Nei repository pubblici GitHub disattiva i workflow pianificati
   dopo 60 giorni senza attività nel repository. In quel caso il monitoraggio tace: va riattivato
   dalla scheda Actions.
4. **Nessuno controlla il controllore.** Silenzio non significa che tutto funzioni. Se GitHub Actions
   è fermo, lo sono sia Persist sia il monitoraggio. Se il controllo stesso fallisce, il run risulta
   fallito e GitHub avvisa secondo le preferenze personali, a ogni fallimento.
5. **Un Persist manuale conta come riuscito** e può rimandare l'avviso fino a 4 ore.
6. **Persist riuscito non vuol dire dati completi.** Il controllo non legge il numero di righe né lo
   stato di ingestion, Silver o Gold.
7. **La consegna dipende dalle preferenze di notifica GitHub** e dai filtri della casella email.

## Attivazione (ogni passo richiede l'autorizzazione del proprietario)

1. Merge. Le esecuzioni pianificate partono, ma il job viene saltato.
2. Avvio manuale con `dry_run` attivo: la decisione compare nel riepilogo del run, senza scritture.
3. Creazione della variabile di repository `RMI_PERSIST_MONITOR_ENABLED` con valore `true`.
4. Verifica che la prima issue generi davvero una notifica al proprietario.

Se in quel momento Persist è fermo da oltre 4 ore, il primo controllo apre subito una issue.

**Disattivazione:** rimuovere la variabile o darle un altro valore. Una issue aperta resta aperta e va
chiusa a mano.

## Riferimenti

- [Evento `schedule`](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
- [Disattivazione dei workflow](https://docs.github.com/en/actions/managing-workflow-runs/disabling-and-enabling-a-workflow)
- [Configurazione delle notifiche](https://docs.github.com/en/subscriptions-and-notifications/get-started/configuring-notifications)
- [Dispatch di Persist](PERSISTENCE_EVENT_DISPATCH.md)
