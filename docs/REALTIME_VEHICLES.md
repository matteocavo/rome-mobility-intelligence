# Mappa veicoli GTFS-Realtime (MVP)

Livello informativo **separato** dalle predizioni ML nella mappa centrale. Nessuna inferenza ML
realtime, nessun Trip Updates / Service Alerts, nessun accesso a Databricks, Neon o GitHub Persist.

## Endpoint

| Endpoint | Comportamento |
| --- | --- |
| `GET /public/realtime/vehicles?route_id=` | Ultimo snapshot Vehicle Positions (`fresh` o `stale`); 503 se non disponibile o disabilitato |
| `GET /public/realtime/status` | Stato locale (cache, backoff, kill switch); non contatta mai il provider |

Rate limit e header di sicurezza sono quelli del bucket `/public/`.

## Acquisizione (architettura on-demand)

- Nessun poller permanente: il feed viene scaricato solo quando arriva una richiesta e la cache è scaduta.
- Cache in memoria con TTL 60 s e single-flight (`asyncio.Lock`): N richieste simultanee = 1 download.
- Errori upstream: backoff esponenziale 15→300 s; si serve l'ultimo snapshot valido marcato `stale`
  fino a 900 s, poi 503.
- Download con redirect limitati, timeout 3 s/6 s, tetto di byte, allowlist host dopo i redirect,
  filtro bounding box di Roma, massimo 3000 veicoli.
- Kill switch: `REALTIME_ENABLED=false`. Parametri in `.env.example`.
- Parsing con `gtfs-realtime-bindings` in thread; `httpx` è dipendenza runtime.

## Frontend

Layer marker neutri (grigi) in `CentralMobilityMap`, filtro linea, orario di aggiornamento e
indicatore di freschezza, stati loading/stale/unavailable/error. Refresh ogni 60 s solo con mappa
visibile e pagina attiva; zoom e centro non vengono mai reimpostati.

## Fonte e limiti

Dati: Roma Servizi per la Mobilità (feed GTFS-Realtime ufficiale). Dati informativi, senza garanzia.
**Licenza di riutilizzo non verificata**: nessuna licenza è dichiarata e nessun limite di polling è
documentato dal provider; l'MVP limita le richieste a ≤1 al minuto per istanza.
Su Render Free il cold start (sleep dopo 15 minuti) ritarda la prima risposta.

## Misura risorse (Linux, cgroup v2, 512 MiB, swap 0)

`python -m scripts.realtime_memory_probe --feed <fixture.pb>` dentro un cgroup con
`memory.max=512M` e `memory.swap.max=0`. Fixture locale (feed reale da 144 KB, 1360 veicoli),
modello sklearn caricato, FastAPI e connector importati, 40 cicli download+parse+risposta con 8
richieste concorrenti. Il provider non viene contattato.

| Metrica | Valore |
| --- | --- |
| RSS con modello caricato (prima) | ~236 MiB |
| Picco RSS durante i cicli | ~245 MiB (+~10 MiB) |
| Picco cgroup `memory.peak` | ~464 MiB (include page cache riclamabile) |
| Eventi OOM / `max` | 0 / 0 |
| CPU per ciclo | ~10–16 ms |

Limiti della misura: modello sintetico di test (l'artifact reale è ≤32 MiB) e nessuna connessione
Databricks/DB aperta; il margine va riverificato su Render dopo il deploy.
