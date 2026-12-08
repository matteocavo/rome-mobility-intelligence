import type { Language } from '../i18n/translations';
import type { RealtimeStatus } from './useRealtimeVehicles';

export const REALTIME_ATTRIBUTION = 'Roma Servizi per la Mobilità';
const text = {
  it: {
    title: 'Posizioni in tempo quasi reale', toggle: 'Mostra posizioni reali', line: 'Linea', allLines: 'Tutte le linee',
    updated: 'Aggiornato', feedTime: 'Dato del feed', vehicles: 'veicoli', refreshNote: 'Aggiornamento ogni 60 s con mappa visibile.',
    legend: 'Veicolo (posizione GTFS-Realtime)', source: 'Fonte', stopped: 'fermo', speed: 'velocità', kmh: 'km/h',
    disclaimer: 'Dati forniti a titolo informativo e di supporto al viaggio; possono essere ritardati o incompleti. Non sono previsioni del modello ML. Licenza di riutilizzo non verificata.',
    status: { idle: 'In attesa', loading: 'Caricamento…', fresh: 'Aggiornato', stale: 'Dati non recenti', unavailable: 'Non disponibile', error: 'Errore' } as Record<RealtimeStatus, string>,
  },
  en: {
    title: 'Near real-time positions', toggle: 'Show live positions', line: 'Route', allLines: 'All routes',
    updated: 'Updated', feedTime: 'Feed time', vehicles: 'vehicles', refreshNote: 'Refreshes every 60 s while the map is visible.',
    legend: 'Vehicle (GTFS-Realtime position)', source: 'Source', stopped: 'stopped', speed: 'speed', kmh: 'km/h',
    disclaimer: 'Data provided for information and travel support only; it may be delayed or incomplete. Not ML model predictions. Reuse licence not verified.',
    status: { idle: 'Idle', loading: 'Loading…', fresh: 'Fresh', stale: 'Stale data', unavailable: 'Unavailable', error: 'Error' } as Record<RealtimeStatus, string>,
  },
};
export const realtimeText = (language: Language) => text[language];
