# SparkPulse Server

Telemetry + local-inference endpoint for the **SparkPulse** Android app.
Runs on an **NVIDIA DGX Spark** and exposes, over your private network
(Tailscale or LAN):

- live system telemetry: GPU, CPU (aggregate + per-core), unified memory,
  temperatures, power, network, disk, top processes, uptime, system info
- history time series with fixed time windows (5 min – 24 h)
- the local model list behind a llama-swap router (Basalt peers included)
- an inference proxy to those local models

No authentication by design — **bind it to a private address only**
(see [SECURITY.md](SECURITY.md)).

## Requirements

- Python 3.10+, `psutil`
- `nvidia-smi` on the host (DGX Spark)
- Optional: a local OpenAI-compatible model router (default llama-swap)
  for the model list / chat endpoints

## Configuration

All user data lives in **one file**: `config.env` next to the server
(gitignored; committed template: `config.env.template`). No personal value
is hardcoded in code; `SPARKPULSE_*` environment variables override the file.

| Variable | Meaning | Default |
|---|---|---|
| `SPARKPULSE_HOST` | address reachable from the phone (e.g. DGX Tailscale IP) | `127.0.0.1` |
| `SPARKPULSE_PORT` | listen port | `8787` |
| `SPARKPULSE_ROUTER_BASE` | model router base URL | `http://127.0.0.1:8180` |
| `SPARKPULSE_BASALT_BASE` | Basalt peer-status base URL | `http://127.0.0.1:8095` |

`config.env` is re-read on change: ROUTER/BASALT apply live, HOST/PORT at
restart.

## Run

```bash
cp config.env.template config.env   # edit values
pip install psutil
python3 status_server.py
# or as a user service (adjust the clone path in the unit if needed):
cp sparkpulse-status.service ~/.config/systemd/user/
systemctl --user enable --now sparkpulse-status
```

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/status.json` | instant telemetry: cpu (per-core, freq, temp), gpu (util, temp, power, clock, VRAM), memory/swap, network, disk, system info, loaded model, top-10 processes (pid, ppid, user, cpu/mem %, RSS, elapsed, full cmdline), uptime |
| GET | `/api/history?range=5m\|15m\|1h\|6h\|24h` | time series on a **fixed window**: response carries `start`/`end`; raw 1 s samples for short ranges, peak-preserving min–max buckets for long ones. In-memory 1 s ring (1 h) + persisted 1-minute rollups (24 h, `history_minutes.json`, gitignored) |
| GET | `/api/models` | router models (incl. `basalt/*` peers) with loaded state |
| POST | `/api/commands` | `{"action":"switch_model","model":"<alias>"}` |
| POST | `/api/chat` | `{"model":"<alias>","messages":[...],"max_tokens":N?}` → OpenAI-shaped router response |
| POST | `/api/chat/stream` | same, SSE streaming passthrough |

## License

AGPL-3.0 — see [LICENSE](LICENSE).
