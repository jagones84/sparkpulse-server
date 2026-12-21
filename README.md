# SparkPulse Server (DGX)

Endpoint di telemetria e inferenza per l'app Android **SparkPulse**: espone lo
stato della DGX Spark (GPU, memoria unificata, modello caricato, processi),
l'elenco dei modelli locali dietro il router llama-swap (peer Basalt inclusi)
e un proxy di inferenza verso quei modelli.

> **Stato: resuscitato il 2026-12-21** — servizio systemd `sparkpulse-status`
> attivo, `/status.json` e `/api/chat` provati dal vivo. Resta WIP:
> API/schema possono cambiare.

## Requisiti
- Python 3
- `psutil`
- `nvidia-smi` disponibile sulla macchina (DGX)
- Un router locale OpenAI-compatible (default: llama-swap) per modelli/inferenza

## Configurazione
Tutti i dati utente stanno in **un solo file**: `config.env` accanto al
server (gitignorato; modello committato: `config.env.template`). Nessun
valore personale è hardcoded nel codice; le variabili d'ambiente
`SPARKPULSE_*` hanno la precedenza sul file.

- `SPARKPULSE_HOST` — indirizzo raggiungibile dal telefono (es. IP Tailscale
  della DGX). Default `127.0.0.1` (solo locale).
- `SPARKPULSE_PORT` — porta (default `8787`).
- `SPARKPULSE_ROUTER_BASE` — base del router modelli (default
  `http://127.0.0.1:8180`, llama-swap).
- `SPARKPULSE_BASALT_BASE` — base del server Basalt per lo stato dei peer
  (default `http://127.0.0.1:8095`).

Il file viene **riletto a ogni modifica** (mtime): ROUTER/BASALT si applicano
a caldo, senza riavvio; HOST/PORT si applicano al riavvio del servizio.

## Avvio
```bash
cp config.env.template config.env   # poi modifica i valori
python3 status_server.py
# oppure, come servizio:
cp sparkpulse-status.service ~/.config/systemd/user/
systemctl --user enable --now sparkpulse-status
```

## Endpoint
| Metodo | Path | Descrizione |
|---|---|---|
| GET | `/status.json` | telemetria (GPU, memoria, modello, top processi, uptime) |
| GET | `/api/models` | modelli del router (include i peer `basalt/*`, stato da Basalt) e stato loaded |
| GET | `/api/history?window_s=300` | campioni in memoria (1/s) |
| POST | `/api/commands` | `{"action":"switch_model","model":"<alias>"}` |
| POST | `/api/chat` | `{"model":"<alias>","messages":[...],"max_tokens":N?}` → inferenza sul modello locale, risposta OpenAI-shaped del router |

## TODO (per considerarlo completo)
- [ ] Test automatici dell'endpoint
- [ ] Schema JSON versionato + contratto stabile con l'app
- [ ] Gestione errori/limiti documentata
