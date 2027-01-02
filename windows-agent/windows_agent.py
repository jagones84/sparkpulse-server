#!/usr/bin/env python3
"""SparkPulse telemetry agent for Windows.

Mirrors the JSON contract of the SparkPulse DGX server (``status_server.py``)
so the Android app renders a Windows PC through the SAME code path. Standard
library only: no psutil, no third-party packages. OS tooling is used and
expected (PowerShell + ``nvidia-smi`` via subprocess).

Endpoints
---------
GET /status.json
GET /api/history?range=5m|15m|1h|6h|24h   (also accepts ``window_s``)
GET /api/models

Honest differences from the DGX (see README): no unified memory, no PSS, no
CPU temperature sensor via stdlib, no load average, no model router. Every
metric that cannot be read is emitted as ``null`` -- never a fabricated value.
"""

import base64
import http.server
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse

# ---------------------------------------------------------------------------
# Configuration (single home for user data: config.env next to this file,
# gitignored -- see config.env.template). SPARKPULSE_* env vars override it.
# ---------------------------------------------------------------------------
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


HOST = _cfg("SPARKPULSE_HOST", "127.0.0.1")
PORT = int(_cfg("SPARKPULSE_PORT", "8788"))
try:
    INTERVAL = float(_cfg("SPARKPULSE_INTERVAL_S", "2"))
except ValueError:
    INTERVAL = 2.0
if INTERVAL <= 0:
    INTERVAL = 2.0

_SYSTEM32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
_POWERSHELL = os.path.join(_SYSTEM32, "WindowsPowerShell", "v1.0", "powershell.exe")
_NVIDIA_SMI = os.path.join(_SYSTEM32, "nvidia-smi.exe")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _gb(bytes_):
    return round(bytes_ / (1024 ** 3), 2)


_CIM_DATE_RE = re.compile(r"(\d+)")


def parse_cim_date(value):
    """Parse a CIM datetime ('/Date(1798893795673)/' or ISO) to epoch seconds.

    Returns a float epoch or None. Pure function (unit-tested).
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    m = _CIM_DATE_RE.search(str(value))
    if not m:
        return None
    return int(m.group(1)) / 1000.0


def _num(value):
    """Map nvidia-smi 'N/A' / '' to None, else float. Pure."""
    if value is None:
        return None
    s = str(value).strip()
    if s in ("", "N/A", "[N/A]", "[Not Supported]", "Not Supported"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def capabilities(process_gpu=True, process_vram=False):
    """Static capability flags -- same keys the DGX server exposes. Pure.

    ``process_gpu`` is True only when the host can report a *real* per-process
    GPU usage figure (Windows: ``nvidia-smi pmon``). ``process_vram`` is True
    only when a *real* per-process VRAM figure is available AND its sum
    reconciles with the device total (see ``parse_process_local_usage``).
    The caller passes both measured values, so on a host that cannot supply
    them the UI hides the sort key instead of showing a dead or invented
    column. The rest is False on Windows: no unified memory, no model router,
    no PSS and (measured) no CPU temperature sensor.
    """
    return {
        "unified_memory": False,
        "process_vram": process_vram,
        "model_router": False,
        "process_pss": False,
        "cpu_temp": False,
        "process_gpu": process_gpu,
    }


# ---------------------------------------------------------------------------
# CPU
# ---------------------------------------------------------------------------
def build_cpu_block(perf_entries, freq_mhz, freq_max_mhz, temp_c=None):
    """Build the ``cpu`` block from PerfOS_Processor rows.

    ``perf_entries`` is a list of ``{"Name", "PercentProcessorTime"}`` where
    Name is ``"0".."N-1"`` or ``"_Total"``. Per-core values are ordered by
    logical index; ``util`` is the whole-machine percentage (``_Total``, or
    the mean of the cores if absent). ``temp_c`` stays null on Windows (no
    stdlib sensor) and ``load`` is empty (no load average). Pure.
    """
    cores = {}
    total = None
    for e in perf_entries or []:
        name = str(e.get("Name"))
        val = e.get("PercentProcessorTime")
        if name == "_Total":
            total = val
        else:
            try:
                cores[int(name)] = val
            except (ValueError, TypeError):
                continue
    per_core = [cores[k] for k in sorted(cores)]
    if total is not None:
        util = round(float(total), 1)
    elif per_core:
        util = round(sum(per_core) / len(per_core), 1)
    else:
        util = None
    return {
        "util": util,
        "per_core": per_core,
        "count": len(per_core),
        "freq_mhz": round(freq_mhz) if freq_mhz else None,
        "freq_max_mhz": round(freq_max_mhz) if freq_max_mhz else None,
        "temp_c": temp_c,
        "load": [],
    }


# ---------------------------------------------------------------------------
# Processes (pure arithmetic; state passed in/out for testability)
# ---------------------------------------------------------------------------
def compute_process_metrics(raw_procs, cpu_prev, dt_s, logical_count, total_bytes, now_ts, limit=10,
                            gpu_pct_by_pid=None, vram_mib_by_pid=None):
    """Compute ``top_procs`` entries from raw CIM process samples.

    ``raw_procs`` items: ``{pid, ppid, name, cmd, cd (epoch float|None),
    um, km (100ns), ws (bytes), user}``. Processes without a command line
    (kernel/system pseudo-processes) are skipped, like the DGX server does.

    CPU is reported in the two conventions the app needs (both computed here):
      * ``cpu_pct``           -- 100.0 == one full logical core, from the delta
                                 of ``um + km`` over ``dt_s`` / one core.
      * ``cpu_percent_total`` -- share of the WHOLE machine (cpu_pct / logical).
      * ``cpu_cores``         -- core-equivalents == cpu_pct / 100.

    ``gpu_pct_by_pid`` maps a PID to its real GPU (SM) utilisation in percent
    (``nvidia-smi pmon``); a process not present maps to a null
    ``gpu_percent``. The GPU figure is a share of the whole machine's GPU
    (single-GPU host), the same convention as ``cpu_percent_total``.

    ``vram_mib_by_pid`` maps a PID to its dedicated VRAM in MiB (Windows GPU
    performance counters, ``LocalUsage``); a process not present maps to a
    null ``vram_mib``. Only ever passed in when the source reconciles with the
    device total.

    Returns ``(metrics_sorted_by_system_mem_desc, new_cpu_state)``. Pure over
    its inputs; the caller owns persistence of the returned CPU state.
    """
    new_prev = {}
    out = []
    logical = logical_count or 1
    gpu_pct_by_pid = gpu_pct_by_pid or {}
    vram_mib_by_pid = vram_mib_by_pid or {}
    for p in raw_procs or []:
        pid = p.get("pid")
        if pid is None:
            continue
        cmd = p.get("cmd")
        if not cmd or not str(cmd).strip():
            continue
        ws = p.get("ws") or 0
        cpu_t = (p.get("um") or 0) + (p.get("km") or 0)
        cd = p.get("cd")
        prev = (cpu_prev or {}).get(pid)
        if prev is not None and prev[0] == cd and dt_s and dt_s > 0:
            dcpu = cpu_t - prev[1]
            if dcpu < 0:
                dcpu = 0
            cpu_pct = round(100.0 * (dcpu / 1e7) / dt_s, 1)
        else:
            cpu_pct = 0.0
        new_prev[pid] = (cd, cpu_t)
        rss_mb = round(ws / 1e6, 1)
        mem_gb = _gb(ws)
        out.append({
            "pid": pid,
            "ppid": p.get("ppid"),
            "user": p.get("user"),
            "name": p.get("name") or "?",
            "cmdline": str(cmd),
            "cpu_pct": cpu_pct,
            "cpu_percent_total": round(cpu_pct / logical, 2),
            "cpu_cores": round(cpu_pct / 100.0, 2),
            "gpu_percent": gpu_pct_by_pid.get(pid),
            "vram_mib": vram_mib_by_pid.get(pid),
            "mem_pct": round(ws / total_bytes * 100.0, 1) if total_bytes else 0.0,
            "rss_mb": rss_mb,
            "mem_gb": mem_gb,
            "pss_mb": None,
            "system_mem_gb": mem_gb,
            "elapsed_s": round(now_ts - cd) if cd else None,
        })
    out.sort(key=lambda x: x["system_mem_gb"] or 0.0, reverse=True)
    return out[:limit], new_prev


def reconcile_memory(used_gb, procs_sum_gb):
    """Return ``(procs_sum_gb, other_gb)`` so sum + other == used, other >= 0."""
    procs_sum_gb = round(procs_sum_gb, 2)
    other = round(max(0.0, (used_gb or 0.0) - procs_sum_gb), 2)
    return procs_sum_gb, other


# ---------------------------------------------------------------------------
# nvidia-smi parsers (pure)
# ---------------------------------------------------------------------------
def parse_gpu_row(csv_text):
    """Parse one ``--query-gpu`` row into the ``gpu`` block. Pure.

    Field order: util,temp,power,clock_gr,clock_mem,clock_max,mem_used,mem_total.
    ``total_w`` is null on Windows (no equivalent). ``mem_total`` is the card's
    dedicated VRAM capacity (the 3090 Ti reports ~23028 MiB), needed so the app
    can show VRAM used/total as a counter separate from system RAM. Any
    unreadable field is null.
    """
    parts = [p.strip() for p in (csv_text or "").strip().split(",")]
    if len(parts) != 8:
        return None
    util, temp, power, clock_gr, clock_mem, clock_max, mem_used, mem_total = parts
    return {
        "util": _num(util),
        "temp": _num(temp),
        "power_w": _num(power),
        "total_w": None,
        "clock_mhz": _num(clock_gr),
        "mem_clock_mhz": _num(clock_mem),
        "clock_max_mhz": _num(clock_max),
        "_mem_used_mib": _num(mem_used),
        "_mem_total_mib": _num(mem_total),
    }


def parse_gpu_apps(csv_text):
    """Parse ``--query-compute-apps`` rows into ``[{pid, name, vram_mib}]``.

    On Windows/WDDM ``used_memory`` is usually ``[N/A]`` -> ``vram_mib`` null.
    Pure.
    """
    apps = []
    for line in (csv_text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 3:
            continue
        pid_s, name, mib_s = parts
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        apps.append({"pid": pid, "name": name, "vram_mib": _num(mib_s)})
    return apps


def parse_pmon(csv_text):
    """Parse ``nvidia-smi pmon -c 1`` into ``{pid: sm_percent}``. Pure.

    Layout (whitespace-separated): ``gpu  pid  type  sm  mem  enc  dec  jpg
    ofa  command``. Header lines start with ``#``. A ``-`` in the pid or sm
    column means "not reported" (unused process, or a driver that does not
    expose SM utilisation per process) and the row is skipped. On a single-GPU
    host the returned SM utilisation is also the share of the whole machine.
    """
    out = {}
    for line in (csv_text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        pid_s, sm_s = parts[1], parts[3]
        if pid_s == "-" or sm_s == "-":
            continue
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        sm = _num(sm_s)
        if sm is None:
            continue
        out[pid] = sm
    return out


_GPU_INSTANCE_RE = re.compile(r"^pid_(\d+)_luid_")


def _gpu_instance_pid(name):
    """PID encoded in a GPU counter instance name ``pid_<pid>_luid_...``."""
    m = _GPU_INSTANCE_RE.match(str(name or ""))
    return int(m.group(1)) if m else None


def parse_process_local_usage(proc_instances, adapter_instances):
    """Per-process dedicated VRAM from the Windows GPU performance counters.

    Inputs come from one CIM batch:
      * ``proc_instances``  -- ``Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory``
        rows ``{Name, LocalUsage}``; ``Name`` is ``pid_<pid>_luid_<hi>_<lo>_phys_<n>``
        so it encodes both the PID and the adapter LUID.
      * ``adapter_instances`` -- ``...GPUAdapterMemory`` rows
        ``{Name, DedicatedUsage}``, one per adapter (``luid_..._phys_<n>``).

    The discrete GPU is the adapter with the largest ``DedicatedUsage``; its
    value matches ``nvidia-smi`` ``memory.used`` exactly. Instances are summed
    per PID over that ONE adapter only (other adapters are the software/basic
    render devices).

    The counter used is **``LocalUsage``** ("local" = the GPU's own memory),
    never ``DedicatedUsage``: Microsoft documents the dedicated counter as
    wrong (KB 4490156 — it climbs past the card's capacity on a flat device
    total; measured here at 7.2x the device total) while ``LocalUsage``
    reconciles to within a few percent of it and stays flat over time.

    Returns ``(vram_mib_by_pid, device_bytes)``. Pure.
    """
    device_bytes = 0
    chosen = ""
    for a in adapter_instances or []:
        if not isinstance(a, dict):
            continue
        d = a.get("DedicatedUsage")
        if isinstance(d, (int, float)) and d > device_bytes:
            device_bytes = int(d)
            chosen = str(a.get("Name") or "")
    if not chosen:
        return {}, 0
    tail = chosen[len("luid_"):] if chosen.startswith("luid_") else chosen
    totals = {}
    for inst in proc_instances or []:
        if not isinstance(inst, dict):
            continue
        name = str(inst.get("Name") or "")
        pid = _gpu_instance_pid(name)
        if pid is None or not name.endswith(tail):
            continue
        v = inst.get("LocalUsage")
        if not isinstance(v, (int, float)) or v < 0:
            continue
        totals[pid] = totals.get(pid, 0) + int(v)
    return {p: round(v / (1024 * 1024), 1) for p, v in totals.items()}, device_bytes


def gpu_mem_reconciles(vram_mib_by_pid, device_bytes, tolerance=1.05):
    """True when the per-process VRAM sum does not exceed the device total.

    The sum is expected to fall slightly SHORT of the driver figure (the
    driver and the OS hold allocations no process owns, and shared surfaces
    count differently); it must never exceed it. When it does, the source is
    not telling the truth for this machine and the caller must not use it.
    Pure.
    """
    if not vram_mib_by_pid or not device_bytes:
        return False
    return sum(vram_mib_by_pid.values()) <= (device_bytes / (1024 * 1024)) * tolerance


# ---------------------------------------------------------------------------
# OS collection
# ---------------------------------------------------------------------------
def _run(cmd, timeout=5):
    try:
        return subprocess.check_output(
            cmd, text=True, stderr=subprocess.DEVNULL, timeout=timeout
        ).strip()
    except Exception:
        return None


def _run_powershell(script, timeout=20):
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    exe = _POWERSHELL if os.path.exists(_POWERSHELL) else "powershell"
    try:
        raw = subprocess.check_output(
            [exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except Exception:
        return None
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


_PS_TEMPLATE = r"""
$ErrorActionPreference='SilentlyContinue'
$ProgressPreference='SilentlyContinue'
$perf = Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor | Select-Object Name,PercentProcessorTime
$os = Get-CimInstance Win32_OperatingSystem
$net = Get-CimInstance Win32_PerfFormattedData_Tcpip_NetworkInterface | Select-Object Name,BytesReceivedPersec,BytesSentPersec
$disk = Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk -Filter "Name='_Total'" | Select-Object DiskReadBytesPersec,DiskWriteBytesPersec
$ld = Get-CimInstance Win32_LogicalDisk -Filter ("DeviceID='" + $env:SystemDrive + "'") | Select-Object Size,FreeSpace
$pf = Get-CimInstance Win32_PageFileUsage | Select-Object AllocatedBaseSize,CurrentUsage
$all = Get-CimInstance Win32_Process
$gpuPids = __GPU_PIDS__
$known = __KNOWN_PIDS__
$maxNew = 12
$newCount = 0
$top = @($all | Sort-Object WorkingSetSize -Descending | Select-Object -First 24)
$extra = @($all | Where-Object { ($gpuPids -contains $_.ProcessId) -and ($top.ProcessId -notcontains $_.ProcessId) })
$sel = @($top) + @($extra)
$procs = foreach($x in $sel){
  $u = $null
  if (($known -notcontains $x.ProcessId) -and ($newCount -lt $maxNew)) {
    $o = $x | Invoke-CimMethod -MethodName GetOwner
    if ($o) { $u = $o.User }
    $newCount = $newCount + 1
  }
  [PSCustomObject]@{ pid=$x.ProcessId; ppid=$x.ParentProcessId; name=$x.Name; cmd=$x.CommandLine; cd=$x.CreationDate; um=$x.UserModeTime; km=$x.KernelModeTime; ws=$x.WorkingSetSize; user=$u }
}
__STATIC_QUERY__
$gpm = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUProcessMemory | Select-Object Name,LocalUsage
$gam = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUAdapterMemory | Select-Object Name,DedicatedUsage
$obj = [PSCustomObject]@{
  cpu = $cpuStatic
  perf = @($perf)
  mem = [PSCustomObject]@{ total_kb=$os.TotalVisibleMemorySize; free_kb=$os.FreePhysicalMemory; boot=$os.LastBootUpTime; arch=$os.OSArchitecture; caption=$os.Caption; version=$os.Version }
  net = @($net)
  disk = $disk
  logicaldisk = $ld
  pagefile = $pf
  procs = @($procs)
  gpuProcMem = @($gpm)
  gpuAdapterMem = @($gam)
}
$obj | ConvertTo-Json -Compress -Depth 6
"""

_STATIC_QUERY = (
    "$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1; "
    "$cpuStatic = [PSCustomObject]@{ name=$cpu.Name; cores=$cpu.NumberOfCores; "
    "logical=$cpu.NumberOfLogicalProcessors; cur_mhz=$cpu.CurrentClockSpeed; max_mhz=$cpu.MaxClockSpeed }"
)
_STATIC_QUERY_EMPTY = "$cpuStatic = $null"

# Static facts resolved once and reused (CPU model/frequency never change).
_static = {"cpu": None}
_owner_cache = {}
_proc_cpu_prev = {}
_prev_sample_ts = None
_collect_lock = threading.Lock()


def _pid_list(pids):
    return "@(" + ",".join(str(int(p)) for p in sorted(pids)) + ")"


def collect_raw(gpu_pids=None):
    """Run ONE PowerShell batch and return its parsed dict (or {} on failure)."""
    need_static = _static["cpu"] is None
    script = _PS_TEMPLATE.replace("__GPU_PIDS__", _pid_list(gpu_pids or []))
    script = script.replace("__KNOWN_PIDS__", _pid_list(_owner_cache.keys()))
    script = script.replace("__STATIC_QUERY__", _STATIC_QUERY if need_static else _STATIC_QUERY_EMPTY)
    data = _run_powershell(script)
    if not isinstance(data, dict):
        return {}
    if need_static and isinstance(data.get("cpu"), dict):
        _static["cpu"] = data["cpu"]
    return data


def _nvidia_gpu():
    out = _run([
        _NVIDIA_SMI if os.path.exists(_NVIDIA_SMI) else "nvidia-smi",
        "--query-gpu=utilization.gpu,temperature.gpu,power.draw,clocks.gr,clocks.mem,clocks.max.gr,memory.used,memory.total",
        "--format=csv,noheader,nounits",
    ], timeout=5)
    return parse_gpu_row(out) if out else None


def _nvidia_apps():
    out = _run([
        _NVIDIA_SMI if os.path.exists(_NVIDIA_SMI) else "nvidia-smi",
        "--query-compute-apps=pid,process_name,used_memory",
        "--format=csv,noheader,nounits",
    ], timeout=5)
    return parse_gpu_apps(out) if out else []


def _nvidia_pmon():
    """Per-process GPU (SM) utilisation from ``nvidia-smi pmon -c 1``.

    Returns ``{pid: sm_percent}`` on success (possibly empty when no process
    currently uses the GPU), or ``None`` when the command fails so the caller
    can declare the GPU% column genuinely unavailable on this driver.
    """
    out = _run([
        _NVIDIA_SMI if os.path.exists(_NVIDIA_SMI) else "nvidia-smi",
        "pmon", "-c", "1",
    ], timeout=6)
    if out is None:
        return None
    return parse_pmon(out)


def _sum_network(net_rows):
    rx = tx = 0.0
    for row in net_rows or []:
        r = row.get("BytesReceivedPersec")
        t = row.get("BytesSentPersec")
        if isinstance(r, (int, float)):
            rx += r
        if isinstance(t, (int, float)):
            tx += t
    return {"rx_bps": round(rx, 1), "tx_bps": round(tx, 1)}


def build_payload():
    """Collect one telemetry sample matching the DGX ``/status.json`` shape."""
    global _prev_sample_ts, _proc_cpu_prev
    now_wall = time.time()

    apps = _nvidia_apps()
    gpu = _nvidia_gpu()
    pmon = _nvidia_pmon()
    vram_by_pid = {}
    vram_device_bytes = 0
    process_vram = False

    with _collect_lock:
        data = collect_raw(gpu_pids=[a["pid"] for a in apps])

        mem = data.get("mem") or {}
        total_kb = mem.get("total_kb")
        free_kb = mem.get("free_kb")
        total_bytes = (total_kb * 1024) if isinstance(total_kb, (int, float)) else 0
        if isinstance(total_kb, (int, float)) and isinstance(free_kb, (int, float)):
            ram_total_gb = _gb(total_kb * 1024)
            ram_used_gb = _gb((total_kb - free_kb) * 1024)
        else:
            ram_total_gb = ram_used_gb = None

        # Per-process CPU uses the wall-clock delta between samples.
        dt_s = (now_wall - _prev_sample_ts) if _prev_sample_ts else 0.0

        raw_procs = data.get("procs") or []
        for p in raw_procs:
            p["cd"] = parse_cim_date(p.get("cd"))
            if p.get("user"):
                _owner_cache[p["pid"]] = p["user"]
            else:
                p["user"] = _owner_cache.get(p.get("pid"))
        cpu_static = _static["cpu"] or {}
        cpu_block = build_cpu_block(
            data.get("perf") or [],
            cpu_static.get("cur_mhz"),
            cpu_static.get("max_mhz"),
            temp_c=None,
        )
        # Logical CPU count for the whole-machine normalization: the per-core
        # samples are authoritative; the static CPU row is the fallback.
        logical = cpu_block.get("count") or cpu_static.get("logical") or 0

        # Per-process dedicated VRAM from the GPU performance counters; only
        # used when the sum reconciles with the device total (never invented).
        vram_by_pid, vram_device_bytes = parse_process_local_usage(
            data.get("gpuProcMem"), data.get("gpuAdapterMem")
        )
        process_vram = gpu_mem_reconciles(vram_by_pid, vram_device_bytes)
        if not process_vram:
            vram_by_pid = {}

        top_procs, new_prev = compute_process_metrics(
            raw_procs, _proc_cpu_prev, dt_s, logical, total_bytes, now_wall, limit=10,
            gpu_pct_by_pid=pmon, vram_mib_by_pid=vram_by_pid,
        )
        _proc_cpu_prev = new_prev
        _prev_sample_ts = now_wall

    # Memory reconciliation: reported processes' system memory + explicit rest.
    used = ram_used_gb if ram_used_gb is not None else 0.0
    procs_sum_gb, other_gb = reconcile_memory(
        used, sum((p.get("system_mem_gb") or 0.0) for p in top_procs)
    )

    pf = data.get("pagefile") or {}
    swap_total_mb = pf.get("AllocatedBaseSize")
    swap_used_mb = pf.get("CurrentUsage")

    ld = data.get("logicaldisk") or {}
    size = ld.get("Size")
    free = ld.get("FreeSpace")
    if isinstance(size, (int, float)) and isinstance(free, (int, float)):
        disk_used_gb, disk_total_gb = _gb(size - free), _gb(size)
    else:
        disk_used_gb = disk_total_gb = None
    disk_perf = data.get("disk") or {}

    proc_by_pid = {p.get("pid"): p for p in (data.get("procs") or [])}
    gpu_procs = []
    for a in apps:
        src = proc_by_pid.get(a["pid"]) or {}
        vram = vram_by_pid.get(a["pid"])
        gpu_procs.append({
            "pid": a["pid"],
            "name": a["name"],
            "cmdline": src.get("cmd") or None,
            "vram_mib": vram if vram is not None else a["vram_mib"],
        })
    gpu_procs.sort(key=lambda a: a["vram_mib"] if a["vram_mib"] is not None else -1, reverse=True)

    boot = parse_cim_date(mem.get("boot"))
    uptime_s = round(now_wall - boot) if boot else None

    os_str = "%s %s" % (mem.get("caption"), mem.get("version")) if mem.get("caption") else None
    arch = mem.get("arch") or os.environ.get("PROCESSOR_ARCHITECTURE")

    vram_used_gb = None
    vram_total_gb = None
    if gpu and gpu.get("_mem_used_mib") is not None:
        vram_used_gb = round(gpu["_mem_used_mib"] / 1024.0, 2)
    if gpu and gpu.get("_mem_total_mib") is not None:
        vram_total_gb = round(gpu["_mem_total_mib"] / 1024.0, 2)

    return {
        "ts": round(now_wall),
        "host": socket.gethostname(),
        "host_kind": "windows",
        "capabilities": capabilities(process_gpu=pmon is not None, process_vram=process_vram),
        "system": {
            "os": os_str,
            "arch": arch,
            "cpu_name": (cpu_static.get("name") or "").strip() or None,
        },
        "cpu": cpu_block,
        "gpu": {
            "util": gpu.get("util") if gpu else None,
            "temp": gpu.get("temp") if gpu else None,
            "power_w": gpu.get("power_w") if gpu else None,
            "total_w": None,
            "clock_mhz": gpu.get("clock_mhz") if gpu else None,
            "mem_clock_mhz": gpu.get("mem_clock_mhz") if gpu else None,
            "clock_max_mhz": gpu.get("clock_max_mhz") if gpu else None,
        },
        "memory": {
            "unified_used_gb": None,
            "unified_total_gb": None,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
            "system_used_gb": ram_used_gb,
            "system_total_gb": ram_total_gb,
            "system_procs_sum_gb": procs_sum_gb,
            "system_procs_count": len(top_procs),
            "system_other_gb": other_gb,
            "system_reconcile_tolerance_gb": 1.0,
            "vram_used_gb": vram_used_gb,
            "vram_total_gb": vram_total_gb,
            "swap_used_gb": round(swap_used_mb / 1024.0, 2) if isinstance(swap_used_mb, (int, float)) else None,
            "swap_total_gb": round(swap_total_mb / 1024.0, 2) if isinstance(swap_total_mb, (int, float)) else None,
        },
        "network": _sum_network(data.get("net")),
        "disk": {
            "used_gb": disk_used_gb,
            "total_gb": disk_total_gb,
            "read_bps": _num(disk_perf.get("DiskReadBytesPersec")),
            "write_bps": _num(disk_perf.get("DiskWriteBytesPersec")),
        },
        # No model router on the PC; the section is genuinely empty, not an error.
        "model": {"loaded": False, "name": None, "vram_gb": None, "pid": None},
        "gpu_processes": gpu_procs,
        "gpu_graphics_processes": [],
        "gpu_mem_note": "Windows WDDM: per-process VRAM comes from the GPU "
                        "performance counters (\\GPU Process Memory(*)\\Local Usage) "
                        "summed per PID on the discrete adapter; the sum runs a few "
                        "percent below the driver figure (allocations no process owns). "
                        "vram_used_gb/vram_total_gb are the card's DEDICATED VRAM, a "
                        "counter separate from system RAM. Windows has no unified "
                        "memory, PSS or CPU temperature sensor.",
        "top_procs": top_procs,
        "uptime_s": uptime_s,
    }


# ---------------------------------------------------------------------------
# History (mirrors the DGX server: 1h raw ring + 1-minute rollups on disk)
# ---------------------------------------------------------------------------
MAX_HISTORY = 3600  # raw-sample ring ceiling (in-memory)
MINUTE_HISTORY_MAX = 1440
_MINUTE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history_minutes.json")

history_buffer = []
history_lock = threading.Lock()
_load_lock = threading.Lock()
minute_buffer = []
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
                "memory": {"unified_used_gb": _avg(acc, ("memory", "unified_used_gb")), "unified_used_gb_min": _extreme(acc, ("memory", "unified_used_gb"), min), "unified_used_gb_max": _extreme(acc, ("memory", "unified_used_gb"), max),
                           "system_used_gb": _avg(acc, ("memory", "system_used_gb")), "system_used_gb_min": _extreme(acc, ("memory", "system_used_gb"), min), "system_used_gb_max": _extreme(acc, ("memory", "system_used_gb"), max),
                           "vram_used_gb": _avg(acc, ("memory", "vram_used_gb")), "vram_used_gb_min": _extreme(acc, ("memory", "vram_used_gb"), min), "vram_used_gb_max": _extreme(acc, ("memory", "vram_used_gb"), max),
                           "vram_used_pct": _avg(acc, ("memory", "vram_used_pct")), "vram_used_pct_min": _extreme(acc, ("memory", "vram_used_pct"), min), "vram_used_pct_max": _extreme(acc, ("memory", "vram_used_pct"), max)},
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


def _push_history(p):
    """Append one telemetry sample to the ring buffer + minute rollup."""
    try:
        mem = p.get("memory") or {}
        vram_used = mem.get("vram_used_gb")
        vram_total = mem.get("vram_total_gb")
        vram_pct = (
            round(vram_used / vram_total * 100.0, 1)
            if isinstance(vram_used, (int, float)) and isinstance(vram_total, (int, float)) and vram_total > 0
            else None
        )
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
            # System RAM and the card's dedicated VRAM are two separate series,
            # so the app can plot them as two separate charts.
            "memory": {"unified_used_gb": mem.get("unified_used_gb"),
                       "system_used_gb": mem.get("system_used_gb"),
                       "vram_used_gb": vram_used,
                       "vram_used_pct": vram_pct},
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
                 ("memory", "unified_used_gb"), ("memory", "system_used_gb"),
                 ("memory", "vram_used_gb"), ("memory", "vram_used_pct"),
                 ("network", "rx_bps"), ("network", "tx_bps"),
                 ("disk", "read_bps"), ("disk", "write_bps")]


def _bucketize(samples, bucket_s):
    """Fixed time buckets, peak-preserving min-max envelope + bucket mean.

    Same bucketing rules as the DGX server. Every exposed metric key is always
    emitted, with null min/max/mean when a bucket has no numeric value (e.g.
    ``cpu.temp_c`` on Windows) so the contract keys are never missing.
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
            sec = sample.setdefault(section, {})
            if avgs:
                sec[key] = round(sum(avgs) / len(avgs), 2)
                sec[key + "_min"] = round(min(mins), 2)
                sec[key + "_max"] = round(max(maxs), 2)
            else:
                sec.setdefault(key, None)
                sec.setdefault(key + "_min", None)
                sec.setdefault(key + "_max", None)
        out.append(sample)
    return out


def history_response(window_s):
    now = round(time.time())
    with history_lock:
        if window_s <= MAX_HISTORY:
            source = [s for s in history_buffer if s["ts"] >= now - window_s]
        else:
            source = [s for s in minute_buffer if s["ts"] >= now - window_s]
        if window_s <= 900:
            history, bucket_s = list(source), 1
        else:
            bucket_s = max(1, window_s // 240)
            history = _bucketize(source, bucket_s)
    return {"window_s": window_s, "start": now - window_s, "end": now,
            "bucket_s": bucket_s, "samples": history}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
_latest = {"payload": None}
_latest_lock = threading.Lock()


def _get_payload():
    with _latest_lock:
        p = _latest["payload"]
    if p is None:
        p = build_payload()
        with _latest_lock:
            _latest["payload"] = p
    return p


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            self._route()
        except Exception as exc:  # never drop the socket without a response
            try:
                self._send_json({"error": str(exc)}, status=500)
            except Exception:
                pass

    def _route(self):
        path = self.path.split("?", 1)[0]
        if path == "/status.json":
            self._send_json(_get_payload(), cache_no_store=True)
        elif path == "/api/models":
            # No model router on this PC: the section is genuinely empty.
            self._send_json({"models": [], "ts": round(time.time())})
        elif path == "/api/history":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            ranges = {"5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "24h": 86400}
            window_s = ranges.get((qs.get("range") or [""])[0])
            if window_s is None:
                try:
                    window_s = int((qs.get("window_s") or ["300"])[0])
                except ValueError:
                    window_s = 300
            self._send_json(history_response(window_s))
        else:
            self.send_error(404)

    def _send_json(self, obj, cache_no_store=False, status=200):
        body = json.dumps(obj, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if cache_no_store:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(15)
        except Exception:
            pass


def _sample_loop():
    while True:
        started = time.time()
        try:
            p = build_payload()
            with _latest_lock:
                _latest["payload"] = p
            _push_history(p)
        except Exception:
            pass
        time.sleep(max(0.0, INTERVAL - (time.time() - started)))


def main():
    # Prime one sample before serving so /status.json is never empty.
    try:
        p = build_payload()
        with _latest_lock:
            _latest["payload"] = p
        _push_history(p)
    except Exception:
        pass
    threading.Thread(target=_sample_loop, daemon=True).start()
    server = http.server.ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
