# SparkPulse Server (DGX)

Endpoint di telemetria per l'app Android **SparkPulse**: espone lo stato della
DGX Spark (GPU, memoria unificata, modello caricato, processi) e i comandi al
router locali (llama-swap/Basalt).

> **Stato: resuscitato il 2026-12-21** — il servizio systemd `sparkpulse-status`
> è attivo sul DGX e `/status.json` risponde sull'IP Tailscale (porta 8787).
> Causa della morte precedente: unit senza `SPARKPULSE_HOST` → bind su
> 127.0.0.1, irraggiungibile dal telefono; poi servizio fermato il 2026-12-13.
> Unit versionata in repo: `sparkpulse-status.service` (installarla in
> `~/.config/systemd/user/`, poi `systemctl --user enable --now sparkpulse-status`).
> Resta WIP: API/schema possono cambiare.

## Requisiti
- Python 3
- `psutil`
- `nvidia-smi` disponibile sulla macchina (DGX)

## Configurazione
Copia `.env.template` in `.env` (gitignorato) e imposta:

- `SPARKPULSE_HOST` — indirizzo raggiungibile dal telefono (es. l'IP **Tailscale**
  della DGX). Default: `127.0.0.1` (solo locale, non raggiungibile dal telefono).
- `SPARKPULSE_PORT` — porta (default `8787`).

Nessun indirizzo di rete personale è committato: host e porta arrivano
dall'ambiente.

## Avvio
```bash
set -a; . ./.env; set +a
python3 status_server.py
```

## Endpoint
| Metodo | Path | Descrizione |
|---|---|---|
| GET | `/status.json` | telemetria (GPU, memoria, modello, top processi, uptime) |
| GET | `/api/models` | modelli di llama-swap (`:8180`, unico ingresso; include i peer `basalt/*` da Basalt `:8095`) e stato loaded |
| GET | `/api/history?window_s=300` | campioni in memoria (1/s) |
| POST | `/api/commands` | `{"action":"switch_model","model":"<alias>"}` |

## TODO (per considerarlo completo)
- [ ] Test automatici dell'endpoint
- [ ] Schema JSON versionato + contratto stabile con l'app
- [ ] Gestione errori/limiti documentata
