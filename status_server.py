#!/usr/bin/env python3
"""SparkPulse status endpoint for the DGX Spark (GB10).

Serves GET /status.json matching the SparkPulse Android contract
(single source of truth, see JAG-16):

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

# JAG-127: the bind host is personal network data — never hardcode it. Set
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
                "--query-gpu=utilization.gpu,temperature.gpu,power.draw,power.limit",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        ).strip()
        parts = [p.strip() for p in out.split(",")]
        if len(parts) != 4:
            return None
        util, temp, power, total = parts
        return {
            "util": float(util) if util not in ("N/A", "[N/A]", "") else None,
            "temp": float(temp) if temp not in ("N/A", "[N/A]", "") else None,
            "power_w": float(power) if power not in ("N/A", "[N/A]", "") else None,
            "total_w": float(total) if total not in ("N/A", "[N/A]", "") else None,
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


def _model_info():
    """Detect the loaded llama-server model from processes + GPU apps."""
    gpu_by_pid = {pid: used_mib for pid, _, used_mib in _gpu_apps()}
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


def _top_procs(limit=3):
    out = []
    seen = set()
    for proc in sorted(
        psutil.process_iter(["pid", "name", "memory_info"]),
        key=lambda p: (p.info.get("memory_info").rss if p.info.get("memory_info") else 0),
        reverse=True,
    ):
        try:
            info = proc.info
            if info.get("memory_info") is None:
                continue
            pid = info["pid"]
            if pid in seen:
                continue
            seen.add(pid)
            out.append(
                {
                    "pid": pid,
                    "name": (info["name"] or "?"),
                    "mem_gb": _gb(info.get("memory_info").rss),
                }
            )
            if len(out) >= limit:
                break
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def build_payload():
    gpu = _nvidia_gpu_row() or {}
    vm = psutil.virtual_memory()
    gpu_apps = _gpu_apps()
    vram_used_gb = round(sum(mib for _, _, mib in gpu_apps) / 1024.0, 2)
    model = _model_info()

    # On GB10 the system RAM is the unified memory; nvidia-smi reports N/A
    # for FB memory on this driver, so unified is derived from psutil.
    ram_total_gb = _gb(vm.total)
    ram_used_gb = _gb(vm.used)

    try:
        with open("/proc/uptime") as f:
            uptime_s = float(f.readline().split()[0])
    except Exception:
        uptime_s = round(time.time() - psutil.boot_time())

    return {
        "ts": round(time.time()),
        "host": socket.gethostname(),
        "gpu": {
            "util": gpu.get("util"),
            "temp": gpu.get("temp"),
            "power_w": gpu.get("power_w"),
            "total_w": gpu.get("total_w"),
        },
        "memory": {
            "unified_used_gb": ram_used_gb,
            "unified_total_gb": ram_total_gb,
            "ram_used_gb": ram_used_gb,
            "ram_total_gb": ram_total_gb,
            "vram_used_gb": vram_used_gb,
        },
        "model": model,
        "top_procs": _top_procs(3),
        "uptime_s": round(uptime_s),
    }


# Router endpoints come from the config file (see _router_base/_basalt_base):
# the single entry point is llama-swap, which also proxies the Basalt peer
# as `basalt/<alias>`; Basalt is queried directly only for per-model status,
# which llama-swap does not report for peers.

MAX_HISTORY = 3600  # 1 sample/s -> 1 hour of telemetry in memory
history_buffer = []
history_lock = threading.Lock()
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


def _get_model_status():
    """App contract: {\"models\": [{alias, loaded, status}]} (status loaded|unloaded)."""
    result = []
    for item in _router_models():
        alias = item["alias"]
        loaded = item["status"] == "loaded"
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
            "memory": {"unified_used_gb": (p.get("memory") or {}).get("unified_used_gb")},
        }
        with history_lock:
            history_buffer.append(sample)
            if len(history_buffer) > MAX_HISTORY:
                del history_buffer[: len(history_buffer) - MAX_HISTORY]
    except Exception:
        pass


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
            window_s = int(self.path.split("?window_s=")[1]) if "?window_s=" in self.path else 300
            with history_lock:
                samples = min(window_s, len(history_buffer))
                history = history_buffer[-samples:]
            body = json.dumps(history, indent=2).encode("utf-8")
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
