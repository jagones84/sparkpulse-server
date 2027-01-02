# SparkPulse Windows Agent

Telemetry agent that lets the **SparkPulse** Android app display a **Windows
PC** through the *same code path* it uses for the DGX server. It mirrors the
`/status.json` / `/api/history` / `/api/models` JSON contract of
[`sparkpulse-server`](../README.md) one-to-one, so the app renders a Windows
host with no client change.

Standard library **only** — no `psutil`, no third-party packages. OS tooling is
used and expected: one batched PowerShell/CIM call plus `nvidia-smi` per sample.

## Files

| File | Purpose |
|---|---|
| `windows_agent.py` | the agent (serve + sample loop) |
| `config.env.template` | committed config template (placeholders only) |
| `install_scheduled_task.ps1` | install as a boot-time Scheduled Task (hidden) |
| `test_windows_agent.py` | `unittest` suite for the pure functions |

No personal value (IP, hostname, username, path) is hardcoded in these files.
Real values live in an untracked `config.env`.

## Configuration

`config.env` next to `windows_agent.py` (gitignored). `SPARKPULSE_*`
environment variables override the file. HOST/PORT bind at startup.

| Variable | Meaning | Default |
|---|---|---|
| `SPARKPULSE_HOST` | address to bind (reachable from the phone, e.g. the PC's Tailscale IP) | `127.0.0.1` |
| `SPARKPULSE_PORT` | listen port | `8788` |
| `SPARKPULSE_INTERVAL_S` | sample interval in seconds | `2` |

Install the real config on the PC (never in git):

```powershell
Copy-Item config.env.template config.env
# edit config.env: SPARKPULSE_HOST=<pc-reachable-ip>, SPARKPULSE_PORT=8788
```

## Install

Run on the PC, from this folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\install_scheduled_task.ps1
```

- **Elevated shell** → creates a Scheduled Task `SparkPulseAgent`
  (`/SC ONSTART /RU SYSTEM /RL HIGHEST`), starts at boot, runs hidden
  (`pythonw.exe`), and starts it immediately.
- **Not elevated** → a boot SYSTEM task is not permitted; the installer falls
  back to `sparkpulse-agent.cmd` in the current user's Startup folder (starts
  at logon, hidden because it uses `pythonw.exe`). The chosen mechanism is
  printed at the end.

`pythonw.exe` is auto-discovered (PATH, `%LOCALAPPDATA%\Programs\Python`,
`C:\Program Files\Python*`); override with `-PythonExe <path>`.

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/status.json` | live telemetry (`Cache-Control: no-store`) |
| GET | `/api/history?range=5m\|15m\|1h\|6h\|24h` (or `window_s`) | time series, fixed window, peak-preserving min–max buckets |
| GET | `/api/models` | `{"models": [], "ts": <int>}` |

### `/status.json` keys

Same keys as the DGX server. Top level: `ts`, `host`, `host_kind="windows"`,
`capabilities`, `system{os,arch,cpu_name}`, `cpu`, `gpu`, `memory`, `network`,
`disk`, `model`, `gpu_processes`, `gpu_graphics_processes`, `gpu_mem_note`,
`top_procs`, `uptime_s`.

`capabilities` = `{"unified_memory": false, "process_vram": true,
"model_router": false, "process_pss": false, "cpu_temp": false,
"process_gpu": true}`. `process_gpu` is true only when `nvidia-smi pmon`
returns a parseable table (per-process SM%). `process_vram` is true only while
the per-process VRAM source reconciles with the device total (see below); the
app hides the corresponding sort key when a flag is false instead of showing a
dead column.

`top_procs` (up to 10, sorted by `system_mem_gb` desc) carry the DGX keys:
`pid, ppid, user, name, cmdline, cpu_pct, cpu_percent_total, cpu_cores,
gpu_percent, vram_mib, mem_pct, rss_mb, mem_gb, pss_mb, system_mem_gb,
elapsed_s`. CPU is psutil-style (`cpu_pct` 100 == one logical core) computed
from the delta of `UserModeTime+KernelModeTime` over the sample interval;
`cpu_percent_total` is the share of the whole machine; `cpu_cores =
cpu_pct/100`. `gpu_percent` is the process's GPU (SM) utilisation from
`nvidia-smi pmon`, the share of the machine on a single-GPU host, `null` when
the process has no GPU context. `vram_mib` is the process's **dedicated VRAM**
in MiB (see "Per-process VRAM"). Memory reconciliation holds:
`system_procs_sum_gb + system_other_gb == system_used_gb` within
`system_reconcile_tolerance_gb` (1.0).

### Per-process VRAM

`nvidia-smi` reports per-process GPU memory as `N/A` under WDDM, and NVML
returns `NVML_VALUE_NOT_AVAILABLE`. The agent instead reads the Windows GPU
performance counters (`Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory`,
one instance per `pid_<pid>_luid_<hi>_<lo>_phys_<n>`) and sums
**`LocalUsage`** per PID over the discrete adapter (the one whose
`GPUAdapterMemory.DedicatedUsage` is largest — it matches `nvidia-smi`
`memory.used`).

`LocalUsage`, **not** `DedicatedUsage`: Microsoft documents the dedicated
counter as wrong (KB 4490156) and it measures here at 7.2 × the device total
while still climbing. `LocalUsage` reconciles to 0.965–0.974 of the device
total and stays flat. If the sum ever exceeds the device total by more than 5 %,
the agent withholds the figures and sends `process_vram: false`.

## History

1-hour raw-sample ring in memory + 1-minute rollups persisted next to the
script in `history_minutes.json` (gitignored). Short windows (≤ 15 min) return
raw samples; longer windows return ~240 peak-preserving min–max buckets. The
response window is fixed (`start = end - window_s`); values are never smoothed.

`memory` carries `unified_used_gb` (always `null` here), `system_used_gb`
(system RAM) and `vram_used_gb` / `vram_used_pct` (the card's dedicated VRAM)
as **separate series**, so the app can plot system RAM and GPU VRAM as two
distinct charts.

## Honest differences from the DGX

| Field | Windows | Why |
|---|---|---|
| `memory.unified_used_gb/_total_gb` | `null` | Windows has no unified memory |
| `memory.ram_*` / `system_*` | real | from `Win32_OperatingSystem` |
| `memory.vram_used_gb` | real | `nvidia-smi` device `memory.used` — **dedicated VRAM**, not part of RAM |
| `memory.vram_total_gb` | real | `nvidia-smi` device `memory.total` — the card's VRAM capacity, a counter separate from system RAM |
| `top_procs[].pss_mb` | `null` | Windows has no PSS; `system_mem_gb` is RSS-based |
| `top_procs[].vram_mib` | real | dedicated VRAM from `\GPU Process Memory(*)\Local Usage` on the discrete adapter (the `Dedicated Usage` counter is documented as wrong and measures 7.2× the card); withheld (`null`) if the sum ever exceeds the device total |
| `cpu.temp_c` | `null` | no CPU sensor readable: LibreHardwareMonitor reports `Core (Tctl/Tdie)=0` (its kernel driver cannot read MSRs/SMN, only a foreign `inpoutx64` is loaded) and OpenHardwareMonitor enumerates no temperature sensor at all; the vulnerable-driver blocklist is enabled |
| `cpu.load` | `[]` | Windows has no load average |
| `gpu.total_w` | `null` | no equivalent total-power field |
| `gpu_processes[].vram_mib` | real | filled from the same counter source when nvidia-smi reports `N/A` |
| `model` | `{loaded:false, ...}` | no model router on the PC |
| `/api/models` | `{"models": []}` | genuinely empty, not an error |

Any metric that cannot be read is emitted as `null` — never a fabricated
number. A failed `nvidia-smi` or CIM call degrades to `null`, it never crashes
the agent.

## Test

Runs anywhere (pure functions only):

```bash
python3 test_windows_agent.py
```

## License

AGPL-3.0 — see [../LICENSE](../LICENSE).
