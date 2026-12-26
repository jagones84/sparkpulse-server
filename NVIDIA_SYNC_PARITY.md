# SparkPulse ↔ NVIDIA Sync Resource Monitor — parity checklist

Source: NVIDIA Sync User Guide, "Resource Monitor"
(https://docs.nvidia.com/sync/latest/resource-monitor.html), checked 2026-12-26.
NVIDIA Sync shows: instantaneous values + plots over time for CPU, sRAM,
vRAM, GPU; CPU utilization broken out by individual core (core strip at the
bottom, hover = numeric value); a backward-looking time interval selector /
marquee zoom on the plots; live-only history (erased when the window closes);
"Telemetry Unavailable" state when the connection lapses.

## Checklist vs SparkPulse v1.9.0

| NVIDIA Sync feature | SparkPulse |
|---|---|
| GPU utilization plot | ✅ chart |
| GPU temperature | ✅ chart + tile |
| GPU power draw | ✅ chart + tile (limit as detail) |
| GPU clock | ✅ value (SISTEMA card / CPU card detail) |
| sRAM / unified memory plot | ✅ UMA chart + bar |
| vRAM (GPU app memory) | ✅ value in memory card |
| CPU utilization (aggregate) | ✅ chart + tile |
| CPU per-core breakout | ✅ heatmap grid, 20 core, % in each cell |
| CPU temperature | ✅ chart + tile (acpitz SoC average) |
| CPU frequency / load average | ✅ tiles / card |
| Time interval selection (beyond 5 min) | ✅ 5m / 15m / 1h / 6h / 24h selector, switches all charts |
| History persistence | ✅ server-side: 1 s ring 1 h + 1 min averages 24 h persisted to disk (Sync keeps none) |
| Network throughput | ✅ RX/TX charts + values (beyond Sync) |
| Disk usage + I/O throughput | ✅ values + read/write charts (beyond Sync) |
| Swap | ✅ value |
| Top processes | ✅ top 5 by RAM, with CPU % |
| System info (host, OS, arch, CPU) | ✅ SISTEMA card |
| Uptime | ✅ value |
| Connection / telemetry-unavailable state | ✅ ONLINE / RETRY / OFFLINE badge |
| Marquee drag-zoom on plots | ❌ not implemented (fixed ranges instead) |
| Cluster (multi-device) view | ❌ out of scope (single DGX) |

## API (sparkpulse-server)

- `GET /status.json` — adds `cpu{util,per_core,count,freq_mhz,freq_max_mhz,temp_c,load}`,
  `gpu{clock_mhz,mem_clock_mhz}`, `memory{swap_used_gb,swap_total_gb}`,
  `network{rx_bps,tx_bps}`, `disk{used_gb,total_gb,read_bps,write_bps}`,
  `system{os,arch,cpu_name}`, `top_procs[].cpu_pct` (top 5).
- `GET /api/history?window_s=N` or `?range=5m|15m|1h|6h|24h` —
  ≤1 h from the 1 s ring buffer, longer from persisted 1 min averages.
  Response: `{"window_s": N, "samples": [...]}` (bare array still accepted by old apps).
