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
| GET | `/status.json` | instant telemetry: cpu (per-core, freq, temp), gpu (util, temp, power, clock, VRAM), memory (unified = system RAM, with a reconciling breakdown) / swap, network, disk, system info, loaded model, top-10 processes **by system memory (PSS)** (pid, ppid, user, cpu % (`cpu_pct` core convention + normalized `cpu_percent_total` / `cpu_cores`), mem %, RSS, PSS, elapsed, full cmdline), uptime |
| GET | `/api/history?range=5m\|15m\|1h\|6h\|24h` | time series on a **fixed window**: response carries `start`/`end`; raw 1 s samples for short ranges, peak-preserving min–max buckets for long ones. In-memory 1 s ring (1 h) + persisted 1-minute rollups (24 h, `history_minutes.json`, gitignored) |
| GET | `/api/models` | router models (incl. `basalt/*` peers) with loaded state; read **live** every call — a locally served alias is `loaded` only if the router says so **and** a llama.cpp server process is alive (stale router rows are reported unloaded) |
| POST | `/api/commands` | `{"action":"switch_model","model":"<alias>"}` |
| POST | `/api/chat` | `{"model":"<alias>","messages":[...],"max_tokens":N?}` → OpenAI-shaped router response |
| POST | `/api/chat/stream` | same, SSE streaming passthrough |

`/status.json` also carries a `capabilities` block the app uses to degrade
honestly per host: `{"unified_memory": true, "vram_reconciliation": true,
"model_router": true, "process_pss": true, "cpu_temp": <true when a sensor is
readable>, "process_gpu": false}`. `process_gpu` is false on GB10 because
`nvidia-smi pmon` reports the per-process SM column as `-` (the driver does not
expose per-process GPU utilisation), so the app does not offer a GPU% sort
here; it does where a host actually reports the figure (the Windows agent).

## Memory accounting

On GB10 the system RAM **is** the unified memory, so `unified_*` and
`ram_*` in `/status.json` are the same figure. `memory` also carries a
breakdown that adds up:

- `system_procs_sum_gb` — sum of the reported processes' **system** memory,
  from `/proc/<pid>/smaps_rollup` **PSS** where available (RSS fallback).
  `top_procs` is sorted by this value, descending.
- `system_other_gb` — explicit rest: every other process, the kernel, page
  cache and shared pages not attributed to a listed process.
- `system_procs_sum_gb + system_other_gb == system_used_gb` within
  `system_reconcile_tolerance_gb`.

`vram_used_gb` is **attributed GPU compute memory only** (sum of
`nvidia-smi` compute-apps): a different number from unified memory, not an
extra bucket of it. Graphics/desktop processes that share the unified pool
without a driver figure are listed under `gpu_graphics_processes`.

## License

AGPL-3.0 — see [LICENSE](LICENSE).
