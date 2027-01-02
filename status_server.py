#!/usr/bin/env python3
"""SparkPulse status endpoint for the DGX Spark (GB10).

Serves GET /status.json matching the SparkPulse Android contract
(single source of truth):

{
  "ts": <unix seconds>,
  "host": "<hostname>",
  "gpu": {"util": %, "temp": C, "power_w": W, "total_w": W},
  "memory": {
    "unified_used_gb": ..., "unified_total_gb": ...,
    "ram_used_gb": ..., "ram_total_gb": ...,
    "vram_used_gb": ...
  },
  "model": {"loaded": bool, "name": str, "vram_gb": ..., "pid": ...},
  "top_procs": [{"pid": ..., "name": str, "mem_gb": ...}],
  "uptime_s": ...
}

Missing/unsupported fields are emitted as null (the app tolerates nulls).
Binds to the host in `SPARKPULSE_HOST` on port 8787 (set it to the DGX's
reachable address, e.g. its Tailscale IP; default is loopback only).
"""

import json
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

import psutil

# The bind host is personal network data — never hardcode it. Set
# SPARKPULSE_HOST to the DGX's reachable address (e.g. its Tailscale IP);
# default binds loopback only. (0.0.0.0:8787 may clash with a dashboard on
# 127.0.0.1:8787, so we do not default to it.)
# --- Configuration --------------------------------------------------------
# Single home for user data: `config.env` next to this file (KEY=VALUE,
# gitignored — see config.env.template). Real environment variables override
# the file. The file is re-read whenever its mtime changes, so ROUTER/BASALT
# endpoints apply live with no restart; HOST/PORT bind at startup.
_CONFIG_FILE = os.environ.get(
    "SPARKPULSE_CONFIG",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.env"),
)
_config_cache = {"mtime": None, "values": {}}


def _load_config():
    try:
        mtime = os.path.getmtime(_CONFIG_FILE)
    except OSError:
        mtime = None
    if mtime != _config_cache["mtime"]:
        values = {}
        try:
            with open(_CONFIG_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip()
        except OSError:
            pass
        _config_cache.update(mtime=mtime, values=values)
    merged = dict(_config_cache["values"])
    merged.update({k: v for k, v in os.environ.items() if k.startswith("SPARKPULSE_")})
    return merged


def _cfg(key, default):
    return _load_config().get(key) or default


def _router_base():
    return _cfg("SPARKPULSE_ROUTER_BASE", "http://127.0.0.1:8180").rstrip("/")


def _basalt_base():
    return _cfg("SPARKPULSE_BASALT_BASE", "http://127.0.0.1:8095").rstrip("/")


HOST = _cfg("SPARKPULSE_HOST", "127.0.0.1")
PORT = int(_cfg("SPARKPULSE_PORT", "8787"))


def _gb(bytes_: float) -> float:
    return round(bytes_ / (1024 ** 3), 2)


def _nvidia_gpu_row():
    """Return dict from nvidia-smi or None if unavailable."""
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,temperature.gpu,power.draw,power.limit,clocks.gr,clocks.mem,clocks.max.gr",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        ).strip()
        parts = [p.strip() for p in out.split(",")]
        if len(parts) != 7:
            return None
        util, temp, power, total, clock_gr, clock_mem, clock_max = parts

        def _f(v):
            return float(v) if v not in ("N/A", "[N/A]", "") else None

        return {
            "util": _f(util),
            "temp": _f(temp),
            "power_w": _f(power),
            "total_w": _f(total),
            "clock_mhz": _f(clock_gr),
            "mem_clock_mhz": _f(clock_mem),
            "clock_max_mhz": _f(clock_max),
        }
    except Exception:
        return None


def _gpu_apps():
    """[(pid, name, used_miB)] from nvidia-smi compute-apps, best effort."""
    apps = []
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,process_name,used_memory",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        ).strip()
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) != 3:
                continue
            pid_s, name, miB_s = parts
            try:
                apps.append((int(pid_s), name, float(miB_s)))
            except ValueError:
                pass
    except Exception:
        pass
    return apps


def _model_info(gpu_apps=None):
    """Detect the loaded llama-server model from processes + GPU apps."""
    if gpu_apps is None:
        gpu_apps = _gpu_apps()
    gpu_by_pid = {pid: used_mib for pid, _, used_mib in gpu_apps}
    best = None  # (pid, name, vram_mib, model_name)
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "llama-server" not in name and "llama_server" not in name and name != "basalt":
                continue
            pid = proc.info["pid"]
            vram = gpu_by_pid.get(pid, 0.0)
            cmdline = proc.info.get("cmdline") or []
            model_name = None
            if "--model" in cmdline:
                idx = cmdline.index("--model")
                if idx + 1 < len(cmdline):
                    model_name = os.path.basename(cmdline[idx + 1])
                    for _ext in (".basalt", ".gguf"):
                        if model_name.endswith(_ext):
                            model_name = model_name[: -len(_ext)]
            if best is None or vram > best[2]:
                best = (pid, proc.info["name"], vram, model_name)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if best is None:
        return {"loaded": False, "name": None, "vram_gb": None, "pid": None}
    pid, name, vram_mib, model_name = best
    return {
        "loaded": True,
        "name": model_name,
        "vram_gb": round(vram_mib / 1024.0, 2),
        "pid": pid,
    }


_io_prev = {"ts": None, "net": None, "disk": None}


def _rates():
    """Network/disk throughput (bytes/s) from psutil counters delta."""
    now = time.time()
    try:
        net = psutil.net_io_counters()
        disk = psutil.disk_io_counters()
    except Exception:
        return {"rx_bps": None, "tx_bps": None}, {"read_bps": None, "write_bps": None}
    prev = _io_prev
    net_r, disk_r = {"rx_bps": None, "tx_bps": None}, {"read_bps": None, "write_bps": None}
    if prev["ts"] and now > prev["ts"]:
        dt = now - prev["ts"]
        if prev["net"] is not None:
            net_r = {
                "rx_bps": round((net.bytes_recv - prev["net"].bytes_recv) / dt, 1),
                "tx_bps": round((net.bytes_sent - prev["net"].bytes_sent) / dt, 1),
            }
        if prev["disk"] is not None and disk is not None:
            disk_r = {
                "read_bps": round((disk.read_bytes - prev["disk"].read_bytes) / dt, 1),
                "write_bps": round((disk.write_bytes - prev["disk"].write_bytes) / dt, 1),
            }
    _io_prev.update(ts=now, net=net, disk=disk)
    return net_r, disk_r


def _cpu_temp_c():
    """SoC/CPU temperature: average of acpitz zones on GB10, else None."""
    try:
        temps = psutil.sensors_temperatures()
        vals = [e.current for k, v in temps.items() if k.startswith("acpitz") for e in v]
        return round(sum(vals) / len(vals), 1) if vals else None
    except Exception:
        return None


_cpu_prev = None


def _cpu_times_snapshot():
    """Per-core (busy, total) jiffies from /proc/stat."""
    out = []
    with open("/proc/stat") as f:
        for line in f:
            if not line.startswith("cpu") or line.startswith("cpu "):
                continue
            parts = line.split()[1:]
            vals = [int(v) for v in parts[:8]]
            idle = vals[3] + vals[4]
            out.append((sum(vals) - idle, sum(vals)))
    return out


def _cpu_block():
    # Own /proc/stat delta: psutil.cpu_percent() returned 0.0 for every core
    # in this service (its last-call tracking is disturbed by concurrent
    # callers), so per-core utilization is derived here directly.
    global _cpu_prev
    snap = _cpu_times_snapshot()
    per_core = []
    if _cpu_prev and len(_cpu_prev) == len(snap):
        for (b0, t0), (b1, t1) in zip(_cpu_prev, snap):
            dt = t1 - t0
            per_core.append(round(100.0 * (b1 - b0) / dt, 1) if dt > 0 else 0.0)
    else:
        per_core = [0.0] * len(snap)
    _cpu_prev = snap
    freq = psutil.cpu_freq()
    load1, load5, load15 = psutil.getloadavg()
    return {
        "util": round(sum(per_core) / len(per_core), 1) if per_core else None,
        "per_core": per_core,
        "count": len(per_core),
        "freq_mhz": round(freq.current) if freq else None,
        "freq_max_mhz": round(freq.max) if freq else None,
        "temp_c": _cpu_temp_c(),
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
    }


def _pss_kb(pid):
    """Proportional set size (KiB) from /proc/<pid>/smaps_rollup, else None.

    PSS counts a shared page once per process that maps it, so summing PSS
    over all processes approximates real system memory use without
    double-counting shared libraries. None when the kernel/pid exposes no
    smaps_rollup (then RSS is the fallback).
    """
    try:
        with open("/proc/%d/smaps_rollup" % pid) as f:
            for line in f:
                if line.startswith("Pss:"):
                    return int(line.split()[1])
    except (OSError, ValueError):
        return None
    return None


def _top_procs(limit=10):
    """Top processes by SYSTEM memory (PSS preferred, RSS fallback).

    Fields: pid, ppid, user, name, FULL cmdline (never truncated),
    cpu_pct, cpu_percent_total, cpu_cores, mem_pct, rss_mb, mem_gb (RSS),
    pss_mb and system_mem_gb (PSS when the kernel exposes it, else RSS).
    cpu_percent() needs two reads on the same Process objects, so prime
    all, wait, then read.

    CPU is reported in the two conventions the UI needs, both computed here
    so the app never re-derives them:
      * cpu_pct           — psutil convention: 100% == one full core.
      * cpu_percent_total — share of the WHOLE machine (cpu_pct / n_cpu);
                            202.1% on 20 cores -> 10.1%. This is what the
                            UI shows as the main figure.
      * cpu_cores         — core-equivalents == cpu_pct / 100.
    """
    attrs = ["pid", "ppid", "username", "name", "cmdline",
             "memory_info", "memory_percent", "create_time"]
    procs = []
    for proc in psutil.process_iter(attrs):
        try:
            proc.cpu_percent()
            procs.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    time.sleep(0.25)
    now = time.time()
    ncpu = psutil.cpu_count() or 1
    out = []
    for proc in procs:
        try:
            info = proc.info
            if not info.get("cmdline"):
                continue  # kernel thread / zombie: no cmdline, not a real workload process
            rss = info["memory_info"].rss if info.get("memory_info") else 0
            cmdline = " ".join(info["cmdline"])
            cpu_pct = round(proc.cpu_percent(), 1)
            out.append({
                "pid": info["pid"],
                "ppid": info.get("ppid"),
                "user": info.get("username"),
                "name": info.get("name") or "?",
                "cmdline": cmdline,
                "cpu_pct": cpu_pct,
                "cpu_percent_total": round(cpu_pct / ncpu, 2),
                "cpu_cores": round(cpu_pct / 100.0, 2),
                "mem_pct": round(info.get("memory_percent") or 0.0, 1),
                "rss_mb": round(rss / 1e6, 1),
                "mem_gb": _gb(rss),
                "elapsed_s": round(now - info["create_time"]) if info.get("create_time") else None,
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    # Rank by system memory. PSS (smaps_rollup) is a per-process file read,
    # so probe only the strongest RSS candidates before the final sort:
    # PSS <= RSS, so a true top-`limit` PSS process is inside this window.
    out.sort(key=lambda p: p["rss_mb"], reverse=True)
    for p in out[: max(limit * 4, 24)]:
        pss_kb = _pss_kb(p["pid"])
        if pss_kb is not None:
            p["pss_mb"] = round(pss_kb / 1024.0, 1)
            p["system_mem_gb"] = round(pss_kb / 1024.0 / 1024.0, 2)
        else:
            p["pss_mb"] = None
            p["system_mem_gb"] = p["mem_gb"]
    for p in out:
        p.setdefault("pss_mb", None)
        p.setdefault("system_mem_gb", p["mem_gb"])
    out.sort(key=lambda p: p["system_mem_gb"] or 0.0, reverse=True)
    return out[:limit]


def _gpu_processes(gpu_apps=None):
    """Per-process VRAM from nvidia-smi compute-apps, enriched via psutil.

    Returns [{pid, name, cmdline, vram_mib}] sorted by VRAM desc. This is
    the authoritative "who is using the GPU memory" list on GB10.
    """
    out = []
    for pid, name, mib in (gpu_apps if gpu_apps is not None else _gpu_apps()):
        cmdline = None
        try:
            cmdline = " ".join(psutil.Process(pid).cmdline()) or None
        except Exception:
            pass
        out.append({"pid": pid, "name": name, "cmdline": cmdline, "vram_mib": mib})
    out.sort(key=lambda a: a["vram_mib"], reverse=True)
    return out


def _gpu_graphics_processes(gpu_apps):
    """GPU processes from `nvidia-smi pmon` that are NOT in compute-apps.

    On GB10 these are graphics/desktop contexts (Xorg, browsers, shells):
    the driver gives them no separate memory figure — they share the
    unified memory pool. Listed so the VRAM breakdown can account for
    their existence instead of pretending the compute sum is everything.
    """
    known = {pid for pid, _, _ in gpu_apps}
    out = []
    try:
        raw = subprocess.check_output(["nvidia-smi", "pmon", "-c", "1"], text=True, timeout=5)
        seen = set()
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) < 10 or not parts[1].isdigit():
                continue
            pid = int(parts[1])
            if pid in known or pid in seen:
                continue
            if parts[-1].startswith("-"):
                continue
            seen.add(pid)
            out.append({"pid": pid, "name": parts[-1]})
    except Exception:
        pass
    return out


def _capabilities():
    """What this host (DGX) can actually report. Mirrors the Windows agent's
    block so the shared app UI degrades honestly on either host.

    ``process_gpu`` is False: on GB10 ``nvidia-smi pmon`` reports the per-process
    SM column as ``-`` (the driver does not expose per-process GPU utilisation),
    so the app must not offer a GPU% sort here. ``process_vram`` is True: the
    DGX does expose per-process VRAM (nvidia-smi compute-apps). Every other flag
    is True.
    """
    return {
        "unified_memory": True,
        "process_vram": True,
        "model_router": True,
        "process_pss": True,
        "cpu_temp": _cpu_temp_c() is not None,
        "process_gpu": False,
    }


# psutil's process_iter cache and the /proc reads behind it are not safe to
# run concurrently: with the 1 s history thread and the request threads both
# building a payload, the process list intermittently came back empty or with
# zero memory for every process (the app then showed a meaningless, alphabet-
# ical top-10). One lock serialises payload construction; builds are ~0.5 s.
_payload_lock = threading.Lock()


def build_payload():
    """Serialise payload construction (see ``_payload_lock``)."""
    with _payload_lock:
        return _build_payload()


def _build_payload():
    gpu = _nvidia_gpu_row() or {}
    vm = psutil.virtual_memory()
    gpu_apps = _gpu_apps()
    vram_used_gb = round(sum(mib for _, _, mib in gpu_apps) / 1024.0, 2)
    model = _model_info(gpu_apps)

    # On GB10 the system RAM is the unified memory; nvidia-smi reports N/A
    # for FB memory on this driver, so unified is derived from psutil.
    ram_total_gb = _gb(vm.total)
    ram_used_gb = _gb(vm.used)

    try:
        with open("/proc/uptime") as f:
            uptime_s = float(f.readline().split()[0])
    except Exception:
        uptime_s = round(time.time() - psutil.boot_time())

    # System-memory reconciliation: the processes we report (top by PSS)
    # plus an explicit "rest" bucket must add up to the used total. The
    # rest bucket is honest: it holds every other process, the kernel,
    # page cache and shared pages not attributed to a listed process.
    top_procs = _top_procs(10)
    system_used_gb = ram_used_gb
    system_procs_sum_gb = round(sum((p.get("system_mem_gb") or 0.0) for p in top_procs), 2)
    system_other_gb = round(max(0.0, system_used_gb - system_procs_sum_gb), 2)

    net_r, disk_r = _rates()
    swap = psutil.swap_memory()
    try:
        du = psutil.disk_usage("/")
        disk_block = {"used_gb": _gb(du.used), "total_gb": _gb(du.total), **disk_r}
    except Exception:
        disk_block = {"used_gb": None, "total_gb": None, **disk_r}
    return {
        "ts": round(time.time()),
        "host": socket.gethostname(),
        "capabilities": _capabilities(),
        "system": {
            "os": f"{os.uname().sysname} {os.uname().release}",
            "arch": os.uname().machine,
            "cpu_name": "GB10 Grace (20-core ARM)" if os.uname().machine == "aarch64" else os.uname().machine,
        },
        "cpu": _cpu_block(),
        "gpu": {
            "util": gpu.get("util"),
            "temp": gpu.get("temp"),
            "power_w": gpu.get("power_w"),
            "total_w": gpu.get("total_w"),
            "clock_mhz": gpu.get("clock_mhz"),
            "mem_clock_mhz": gpu.get("mem_clock_mhz"),
            "clock_max_mhz": gpu.get("clock_max_mhz"),
        },
        "memory": {
            # Unified memory == system RAM on GB10. `unified_*` and `ram_*`
            # are the same figure (kept as aliases for older clients).
            "unified_used_gb": ram_used_gb,
            "unified_total_gb": ram_total_gb,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
            # System-memory breakdown that reconciles: processes sum +
            # explicit rest == used, within system_reconcile_tolerance_gb.
            "system_used_gb": system_used_gb,
            "system_total_gb": ram_total_gb,
            "system_procs_sum_gb": system_procs_sum_gb,
            "system_procs_count": len(top_procs),
            "system_other_gb": system_other_gb,
            "system_reconcile_tolerance_gb": 1.0,
            # VRAM attributed to GPU compute processes only — a *different*
            # number from unified memory, not an extra bucket of it.
            "vram_used_gb": vram_used_gb,
            "swap_used_gb": _gb(swap.used),
            "swap_total_gb": _gb(swap.total),
        },
        "network": net_r,
        "disk": disk_block,
        "model": model,
        "gpu_processes": _gpu_processes(gpu_apps),
        "gpu_graphics_processes": _gpu_graphics_processes(gpu_apps),
        "gpu_mem_note": "GB10 unified memory: nvidia-smi FB total is N/A; per-process compute-apps figures are the only attributed GPU memory. Graphics/desktop processes share the same unified pool without a separate per-process figure.",
        "top_procs": top_procs,
        "uptime_s": round(uptime_s),
    }


# Router endpoints come from the config file (see _router_base/_basalt_base):
# the single entry point is llama-swap, which also proxies the Basalt peer
# as `basalt/<alias>`; Basalt is queried directly only for per-model status,
# which llama-swap does not report for peers.

MAX_HISTORY = 3600  # 1 sample/s -> 1 hour of telemetry in memory
history_buffer = []
history_lock = threading.Lock()
# Long-range history: 1-minute averages, 24h, persisted to disk (gitignored)
# so ranges survive restarts.
MINUTE_HISTORY_MAX = 1440
minute_buffer = []
_MINUTE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history_minutes.json")
_minute_acc = {"minute": None, "samples": []}

try:
    with open(_MINUTE_FILE, encoding="utf-8") as _f:
        minute_buffer = json.load(_f)[-MINUTE_HISTORY_MAX:]
except Exception:
    minute_buffer = []


def _persist_minutes():
    try:
        with open(_MINUTE_FILE, "w", encoding="utf-8") as f:
            json.dump(minute_buffer[-MINUTE_HISTORY_MAX:], f)
    except Exception:
        pass


def _avg(samples, path):
    vals = []
    for s in samples:
        cur = s
        for k in path:
            cur = (cur or {}).get(k) if isinstance(cur, dict) else None
        if isinstance(cur, (int, float)):
            vals.append(cur)
    return round(sum(vals) / len(vals), 2) if vals else None


def _extreme(samples, path, fn):
    vals = []
    for s in samples:
        cur = s
        for k in path:
            cur = (cur or {}).get(k) if isinstance(cur, dict) else None
        if isinstance(cur, (int, float)):
            vals.append(cur)
    return round(fn(vals), 2) if vals else None


def _rollup_minute(sample):
    minute = sample["ts"] // 60
    if _minute_acc["minute"] is None:
        _minute_acc.update(minute=minute, samples=[sample])
        return
    if minute != _minute_acc["minute"]:
        acc = _minute_acc["samples"]
        if acc:
            minute_buffer.append({
                "ts": _minute_acc["minute"] * 60,
                "gpu": {"util": _avg(acc, ("gpu", "util")), "util_min": _extreme(acc, ("gpu", "util"), min), "util_max": _extreme(acc, ("gpu", "util"), max),
                        "temp": _avg(acc, ("gpu", "temp")), "temp_min": _extreme(acc, ("gpu", "temp"), min), "temp_max": _extreme(acc, ("gpu", "temp"), max),
                        "power_w": _avg(acc, ("gpu", "power_w")), "power_w_min": _extreme(acc, ("gpu", "power_w"), min), "power_w_max": _extreme(acc, ("gpu", "power_w"), max)},
                "cpu": {"util": _avg(acc, ("cpu", "util")), "util_min": _extreme(acc, ("cpu", "util"), min), "util_max": _extreme(acc, ("cpu", "util"), max),
                        "temp_c": _avg(acc, ("cpu", "temp_c")), "temp_c_min": _extreme(acc, ("cpu", "temp_c"), min), "temp_c_max": _extreme(acc, ("cpu", "temp_c"), max)},
                "memory": {"unified_used_gb": _avg(acc, ("memory", "unified_used_gb")), "unified_used_gb_min": _extreme(acc, ("memory", "unified_used_gb"), min), "unified_used_gb_max": _extreme(acc, ("memory", "unified_used_gb"), max)},
                "network": {"rx_bps": _avg(acc, ("network", "rx_bps")), "rx_bps_min": _extreme(acc, ("network", "rx_bps"), min), "rx_bps_max": _extreme(acc, ("network", "rx_bps"), max),
                            "tx_bps": _avg(acc, ("network", "tx_bps")), "tx_bps_min": _extreme(acc, ("network", "tx_bps"), min), "tx_bps_max": _extreme(acc, ("network", "tx_bps"), max)},
                "disk": {"read_bps": _avg(acc, ("disk", "read_bps")), "read_bps_min": _extreme(acc, ("disk", "read_bps"), min), "read_bps_max": _extreme(acc, ("disk", "read_bps"), max),
                         "write_bps": _avg(acc, ("disk", "write_bps")), "write_bps_min": _extreme(acc, ("disk", "write_bps"), min), "write_bps_max": _extreme(acc, ("disk", "write_bps"), max)},
            })
            del minute_buffer[:-MINUTE_HISTORY_MAX]
            _persist_minutes()
        _minute_acc.update(minute=minute, samples=[sample])
    else:
        _minute_acc["samples"].append(sample)
model_switch_lock = threading.Lock()


def _fetch_models(base):
    """[{alias, status}] from an OpenAI-style /v1/models list; [] on failure."""
    try:
        with urllib.request.urlopen(base + "/v1/models", timeout=4) as r:
            data = json.loads(r.read().decode("utf-8") or "{}")
        out = []
        for m in data.get("data", []):
            alias = m.get("id")
            if not alias:
                continue
            status = (m.get("status") or {}).get("value", "unknown")
            out.append({"alias": alias, "status": status})
        return out
    except Exception:
        return []


def _valid_aliases():
    """Switchable aliases = the ids llama-swap currently exposes."""
    return [m["alias"] for m in _router_models()]


def _router_models():
    """[{alias, status}] from llama-swap on :8180; [] on failure.

    llama-swap reports status for its own models but not for peers:
    `basalt/<alias>` rows take their status from Basalt (:8095) directly.
    """
    out = _fetch_models(_router_base())
    if any(m["status"] == "unknown" for m in out):
        basalt = {m["alias"]: m["status"] for m in _fetch_models(_basalt_base())}
        for m in out:
            if m["status"] == "unknown" and "/" in m["alias"]:
                m["status"] = basalt.get(m["alias"].split("/", 1)[1], "unknown")
    return out


def _llama_server_alive():
    """True when at least one local llama.cpp server process is alive.

    Ground truth for "is a locally served model really loaded": llama-swap
    keeps reporting `status: loaded` after a crash or an unload that did not
    complete, so the router list alone can be stale.
    """
    for proc in psutil.process_iter(["name"]):
        try:
            name = (proc.info.get("name") or "").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if "llama-server" in name or "llama_server" in name:
            return True
    return False


def _get_model_status():
    """App contract: {\"models\": [{alias, loaded, status}]} (status loaded|unloaded).

    Read live every call — no cache. A locally served alias is reported
    loaded only when the router says so AND a llama.cpp server process is
    actually alive; a stale router row for a dead process is reported as
    unloaded. Peer aliases (e.g. `basalt/<alias>`) are served elsewhere, so
    their router/Basalt verdict stands.
    """
    local_engine_alive = _llama_server_alive()
    result = []
    for item in _router_models():
        alias = item["alias"]
        loaded = item["status"] == "loaded"
        if loaded and "/" not in alias and not local_engine_alive:
            loaded = False  # router row is stale: the process is gone
        result.append({
            "alias": alias,
            "loaded": loaded,
            # anything not loaded maps to "unloaded" so the app keeps the row
            "status": "loaded" if loaded else "unloaded",
        })
    return {"models": result, "ts": round(time.time())}


def _switch_model(alias):
    """Fire-and-forget switch on the router (automatic on the model field).

    Returns True when accepted; the actual router request runs in a daemon
    thread and model_switch_lock is held until the load completes so
    concurrent switches are rejected by do_POST (429).
    """
    if not model_switch_lock.acquire(blocking=False):
        return False

    def _do():
        try:
            payload = json.dumps({"model": alias, "max_tokens": 1}).encode("utf-8")
            req = urllib.request.Request(
                _router_base() + "/v1/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json"},
            )
            # The router may take ~60s+ to load a big model: generous timeout.
            urllib.request.urlopen(req, timeout=300).read()
        except Exception:
            pass
        finally:
            model_switch_lock.release()

    threading.Thread(target=_do, daemon=True).start()
    return True


def _update_history():
    """Append one telemetry sample to the ring buffer (1/s)."""
    try:
        p = build_payload()
        sample = {
            "ts": p.get("ts"),
            "gpu": {
                "util": (p.get("gpu") or {}).get("util"),
                "temp": (p.get("gpu") or {}).get("temp"),
                "power_w": (p.get("gpu") or {}).get("power_w"),
            },
            "cpu": {
                "util": (p.get("cpu") or {}).get("util"),
                "temp_c": (p.get("cpu") or {}).get("temp_c"),
                "per_core": (p.get("cpu") or {}).get("per_core"),
            },
            "memory": {"unified_used_gb": (p.get("memory") or {}).get("unified_used_gb")},
            "network": p.get("network") or {},
            "disk": {k: (p.get("disk") or {}).get(k) for k in ("read_bps", "write_bps")},
        }
        with history_lock:
            history_buffer.append(sample)
            if len(history_buffer) > MAX_HISTORY:
                del history_buffer[: len(history_buffer) - MAX_HISTORY]
            _rollup_minute(sample)
    except Exception:
        pass


_METRIC_PATHS = [("gpu", "util"), ("gpu", "temp"), ("gpu", "power_w"),
                 ("cpu", "util"), ("cpu", "temp_c"),
                 ("memory", "unified_used_gb"),
                 ("network", "rx_bps"), ("network", "tx_bps"),
                 ("disk", "read_bps"), ("disk", "write_bps")]


def _bucketize(samples, bucket_s):
    """Aggregate samples into fixed time buckets, preserving peaks.

    Output sample: bucket mean under the metric key, plus <key>_min and
    <key>_max, so charts draw a min-max envelope + mean line with straight
    segments. No smoothing, no moving average, peaks never clipped away.
    """
    buckets = {}
    for s in samples:
        buckets.setdefault((s["ts"] // bucket_s) * bucket_s, []).append(s)
    out = []
    for b in sorted(buckets):
        sample = {"ts": b}
        for section, key in _METRIC_PATHS:
            avgs, mins, maxs = [], [], []
            for s in buckets[b]:
                d = s.get(section) or {}
                v = d.get(key)
                if isinstance(v, (int, float)):
                    avgs.append(v)
                    mins.append(d.get(key + "_min", v))
                    maxs.append(d.get(key + "_max", v))
            if avgs:
                sec = sample.setdefault(section, {})
                sec[key] = round(sum(avgs) / len(avgs), 2)
                sec[key + "_min"] = round(min(mins), 2)
                sec[key + "_max"] = round(max(maxs), 2)
        out.append(sample)
    return out


def _history_loop():
    while True:
        _update_history()
        time.sleep(1)


class Handler(__import__("http.server").server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/status.json":
            body = json.dumps(build_payload(), indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/models":
            models = _get_model_status()
            body = json.dumps(models, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/history":
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(self.path).query)
            ranges = {"5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "24h": 86400}
            window_s = ranges.get((qs.get("range") or [""])[0])
            if window_s is None:
                try:
                    window_s = int((qs.get("window_s") or ["300"])[0])
                except ValueError:
                    window_s = 300
            now = round(time.time())
            with history_lock:
                if window_s <= MAX_HISTORY:
                    source = [s for s in history_buffer if s["ts"] >= now - window_s]
                else:
                    source = [s for s in minute_buffer if s["ts"] >= now - window_s]
            # Report the fixed window [now-window, now]: clients must pin
            # the chart domain to it, never auto-zoom to the data extent.
            # Raw 1s samples for 5m/15m; peak-preserving buckets (~240
            # points) for longer ranges.
            if window_s <= 900:
                history, bucket_s = source, 1
            else:
                bucket_s = max(1, window_s // 240)
                history = _bucketize(source, bucket_s)
            body = json.dumps(
                {"window_s": window_s, "start": now - window_s, "end": now,
                 "bucket_s": bucket_s, "samples": history}, indent=2
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def _handle_chat(self):
        """POST /api/chat — inference on a local model via the router.

        Body: {model, messages, max_tokens?}. The router (llama-swap) loads
        the model on demand; the reply is the router's OpenAI-shaped JSON,
        passed through unchanged. Long timeout: a cold model can take
        minutes to load.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            alias = data["model"]
            messages = data["messages"]
        except Exception:
            self.send_response(400, "Invalid chat body")
            self.end_headers()
            return
        if alias not in _valid_aliases():
            self.send_response(400, "Invalid model alias")
            self.end_headers()
            return
        payload = {"model": alias, "messages": messages, "stream": False}
        if getattr(self, "_chat_stream", False):
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        if data.get("max_tokens"):
            payload["max_tokens"] = int(data["max_tokens"])
        req = urllib.request.Request(
            _router_base() + "/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                if getattr(self, "_chat_stream", False):
                    # Pipe the router's SSE through line by line, flushing:
                    # the app renders tokens as they arrive, and a client
                    # disconnect (STOP) breaks the loop and closes upstream.
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    for raw in r:
                        self.wfile.write(raw)
                        self.wfile.flush()
                    return
                body = r.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            body = json.dumps({"error": "router unreachable: %s" % e}).encode("utf-8")
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def do_POST(self):
        if self.path == "/api/chat/stream":
            self._chat_stream = True
            self._handle_chat()
        elif self.path == "/api/chat":
            self._handle_chat()
        elif self.path == "/api/commands":
            content_length = int(self.headers["Content-Length"])
            post_data = self.rfile.read(content_length)
            try:
                data = json.loads(post_data.decode("utf-8"))
                if data.get("action") == "switch_model" and "model" in data:
                    alias = data["model"]
                    valid_aliases = _valid_aliases()
                    if alias not in valid_aliases:
                        self.send_response(400, "Invalid model alias")
                        self.end_headers()
                        return
                    if model_switch_lock.locked():
                        self.send_response(429, "Another switch is in progress")
                        self.end_headers()
                        return
                    accepted = _switch_model(alias)
                    if accepted:
                        self.send_response(200, "OK")
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(json.dumps({"accepted": True}).encode("utf-8"))
                    else:
                        self.send_response(409, "Model switch failed")
                        self.end_headers()
                else:
                    self.send_response(400, "Invalid command")
                    self.end_headers()
            except json.JSONDecodeError:
                self.send_response(400, "Invalid JSON")
                self.end_headers()
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):  # keep stdout clean
        pass

    def setup(self):
        super().setup()
        # Bound every connection so a dead half-open socket cannot hold a
        # handler thread forever.
        try:
            self.connection.settimeout(15)
        except Exception:
            pass


# Start history update thread (1 sample/second, ring buffer MAX_HISTORY)
threading.Thread(target=_history_loop, daemon=True).start()

if __name__ == "__main__":
    import http.server
    # ThreadingHTTPServer: a single stuck/slow client (or a blocked psutil scan)
    # must never freeze the whole monitoring endpoint again. A previous
    # single-threaded run hung for ~24h and made SparkPulse report OFFLINE.
    server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()
