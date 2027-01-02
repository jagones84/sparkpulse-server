#!/usr/bin/env python3
"""Unit tests for the PURE functions of windows_agent.py.

Standard library only; runs on any platform (no Windows, no WMI, no
nvidia-smi needed):

    python3 test_windows_agent.py
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import windows_agent as wa  # noqa: E402


class HelpersTest(unittest.TestCase):
    def test_gb(self):
        self.assertEqual(wa._gb(1024 ** 3), 1.0)
        self.assertEqual(wa._gb(16 * 1024 ** 3), 16.0)

    def test_num_maps_na_to_none(self):
        self.assertIsNone(wa._num("N/A"))
        self.assertIsNone(wa._num("[N/A]"))
        self.assertIsNone(wa._num(""))
        self.assertIsNone(wa._num(None))
        self.assertEqual(wa._num("60.56"), 60.56)

    def test_parse_cim_date(self):
        self.assertEqual(wa.parse_cim_date("/Date(1798893795673)/"), 1798893795.673)
        self.assertIsNone(wa.parse_cim_date(None))
        self.assertIsNone(wa.parse_cim_date("not a date"))
        self.assertEqual(wa.parse_cim_date(1234.5), 1234.5)

    def test_capabilities_exact(self):
        self.assertEqual(wa.capabilities(), {
            "unified_memory": False,
            "process_vram": False,
            "model_router": False,
            "process_pss": False,
            "cpu_temp": False,
            "process_gpu": True,
        })
        # A driver without pmon support must announce the GPU column absent.
        self.assertFalse(wa.capabilities(process_gpu=False)["process_gpu"])
        # Per-process VRAM is announced only when the measured source reconciles.
        self.assertTrue(wa.capabilities(process_vram=True)["process_vram"])


class CpuBlockTest(unittest.TestCase):
    def test_per_core_ordered_and_count(self):
        entries = [
            {"Name": "1", "PercentProcessorTime": 50},
            {"Name": "0", "PercentProcessorTime": 10},
            {"Name": "2", "PercentProcessorTime": 20},
            {"Name": "_Total", "PercentProcessorTime": 25},
        ]
        block = wa.build_cpu_block(entries, 3301, 3301)
        self.assertEqual(block["per_core"], [10, 50, 20])
        self.assertEqual(block["count"], 3)
        self.assertEqual(block["util"], 25.0)          # _Total wins
        self.assertEqual(block["freq_mhz"], 3301)
        self.assertEqual(block["freq_max_mhz"], 3301)

    def test_util_falls_back_to_mean_without_total(self):
        entries = [
            {"Name": "0", "PercentProcessorTime": 10},
            {"Name": "1", "PercentProcessorTime": 30},
        ]
        block = wa.build_cpu_block(entries, None, None)
        self.assertEqual(block["util"], 20.0)
        self.assertEqual(block["per_core"], [10, 30])

    def test_windows_static_keys(self):
        block = wa.build_cpu_block([], None, None)
        self.assertEqual(block["per_core"], [])
        self.assertEqual(block["count"], 0)
        self.assertIsNone(block["util"])
        self.assertIsNone(block["temp_c"])             # no sensor on Windows
        self.assertEqual(block["load"], [])            # no load average

    def test_32_logical_processors(self):
        entries = [{"Name": str(i), "PercentProcessorTime": i} for i in range(32)]
        entries.append({"Name": "_Total", "PercentProcessorTime": 3})
        block = wa.build_cpu_block(entries, 3301, 3301)
        self.assertEqual(block["count"], 32)
        self.assertEqual(len(block["per_core"]), 32)


class ProcessMetricsTest(unittest.TestCase):
    def _raw(self, pid, cmd, ws, um, km, cd=1000.0, user="u"):
        return {"pid": pid, "ppid": 0, "name": "x.exe", "cmd": cmd,
                "cd": cd, "um": um, "km": km, "ws": ws, "user": user}

    def test_cpu_normalization(self):
        # um+km delta of 1e7 == 1.0s of CPU over dt 1.0s -> 100% of one core.
        raw = [self._raw(1, "a.exe", 100 * 1024 * 1024, 1e7, 0)]
        prev = {1: (1000.0, 0)}
        procs, new_prev = wa.compute_process_metrics(
            raw, prev, dt_s=1.0, logical_count=8,
            total_bytes=16 * 1024 ** 3, now_ts=2000.0)
        self.assertEqual(len(procs), 1)
        p = procs[0]
        self.assertEqual(p["cpu_pct"], 100.0)
        self.assertEqual(p["cpu_percent_total"], 12.5)
        self.assertEqual(p["cpu_cores"], 1.0)
        self.assertEqual(p["rss_mb"], 104.9)
        self.assertEqual(p["mem_gb"], 0.1)
        self.assertEqual(p["system_mem_gb"], 0.1)
        self.assertIsNone(p["pss_mb"])
        self.assertEqual(p["elapsed_s"], 1000)
        self.assertEqual(new_prev[1], (1000.0, 1e7))

    def test_first_appearance_is_zero(self):
        raw = [self._raw(1, "a.exe", 1024, 5e7, 0)]
        procs, _ = wa.compute_process_metrics(
            raw, {}, dt_s=1.0, logical_count=4, total_bytes=1024 ** 3, now_ts=1.0)
        self.assertEqual(procs[0]["cpu_pct"], 0.0)

    def test_pid_reuse_resets_cpu(self):
        raw = [self._raw(1, "a.exe", 1024, 9e7, 0, cd=9999.0)]
        prev = {1: (1111.0, 0)}   # different creation time -> different process
        procs, _ = wa.compute_process_metrics(
            raw, prev, dt_s=1.0, logical_count=4, total_bytes=1024 ** 3, now_ts=1.0)
        self.assertEqual(procs[0]["cpu_pct"], 0.0)

    def test_null_cmdline_filtered(self):
        raw = [self._raw(1, None, 5 * 1024 ** 3, 0, 0),
               self._raw(2, "   ", 5 * 1024 ** 3, 0, 0),
               self._raw(3, "real.exe", 1024, 0, 0)]
        procs, _ = wa.compute_process_metrics(
            raw, {}, dt_s=1.0, logical_count=4, total_bytes=1024 ** 4, now_ts=1.0)
        self.assertEqual([p["pid"] for p in procs], [3])

    def test_sorted_by_system_mem_desc_and_limit(self):
        raw = [self._raw(i, "p%d.exe" % i, i * 100 * 1024 * 1024, 0, 0)
               for i in range(1, 20)]
        procs, _ = wa.compute_process_metrics(
            raw, {}, dt_s=1.0, logical_count=4,
            total_bytes=64 * 1024 ** 3, now_ts=1.0, limit=10)
        self.assertEqual(len(procs), 10)
        mems = [p["system_mem_gb"] for p in procs]
        self.assertEqual(mems, sorted(mems, reverse=True))
        for p in procs:
            self.assertEqual(p["system_mem_gb"], p["mem_gb"])

    def test_no_prev_state_is_pruned_to_current(self):
        raw = [self._raw(1, "a.exe", 1024, 0, 0)]
        procs, new_prev = wa.compute_process_metrics(
            raw, {99: (0.0, 0)}, dt_s=1.0, logical_count=2,
            total_bytes=1024 ** 3, now_ts=1.0)
        self.assertEqual(set(new_prev), {1})

    def test_gpu_percent_from_pmon_map(self):
        raw = [self._raw(1, "a.exe", 1024, 0, 0),
               self._raw(2, "b.exe", 2048, 0, 0)]
        procs, _ = wa.compute_process_metrics(
            raw, {}, dt_s=1.0, logical_count=4, total_bytes=1024 ** 3, now_ts=1.0,
            gpu_pct_by_pid={1: 57.0})
        by_pid = {p["pid"]: p for p in procs}
        self.assertEqual(by_pid[1]["gpu_percent"], 57.0)
        self.assertIsNone(by_pid[2]["gpu_percent"])  # no pmon row -> null, not 0

    def test_gpu_percent_defaults_to_null(self):
        raw = [self._raw(1, "a.exe", 1024, 0, 0)]
        procs, _ = wa.compute_process_metrics(
            raw, {}, dt_s=1.0, logical_count=2, total_bytes=1024 ** 3, now_ts=1.0)
        self.assertIsNone(procs[0]["gpu_percent"])


class ReconcileTest(unittest.TestCase):
    def test_reconcile_sums(self):
        s, other = wa.reconcile_memory(10.0, 3.4)
        self.assertEqual(s, 3.4)
        self.assertEqual(other, 6.6)
        self.assertAlmostEqual(s + other, 10.0, places=2)

    def test_reconcile_floors_at_zero(self):
        s, other = wa.reconcile_memory(1.0, 5.0)
        self.assertEqual(other, 0.0)


class NvidiaParseTest(unittest.TestCase):
    def test_gpu_row(self):
        row = wa.parse_gpu_row("82, 60.56, 215.95, 2025, 10451, 2100, 22039, 23028")
        self.assertEqual(row["util"], 82.0)
        self.assertEqual(row["temp"], 60.56)
        self.assertEqual(row["power_w"], 215.95)
        self.assertIsNone(row["total_w"])
        self.assertEqual(row["clock_mhz"], 2025.0)
        self.assertEqual(row["mem_clock_mhz"], 10451.0)
        self.assertEqual(row["clock_max_mhz"], 2100.0)
        self.assertEqual(row["_mem_used_mib"], 22039.0)
        self.assertEqual(row["_mem_total_mib"], 23028.0)

    def test_gpu_row_na(self):
        row = wa.parse_gpu_row("N/A, N/A, N/A, N/A, N/A, N/A, N/A, N/A")
        self.assertIsNone(row["util"])
        self.assertIsNone(row["_mem_used_mib"])
        self.assertIsNone(row["_mem_total_mib"])

    def test_gpu_row_bad_field_count(self):
        self.assertIsNone(wa.parse_gpu_row("1, 2, 3"))
        self.assertIsNone(wa.parse_gpu_row("1, 2, 3, 4, 5, 6, 7"))  # old 7-field form

    def test_pmon_per_process_sm(self):
        text = (
            "# gpu        pid  type    sm   mem   enc   dec   jpg   ofa   command \n"
            "# Idx          #   C/G     %     %     %     %     %     %   name \n"
            "    0       2600   C+G    19     2     -     -     -     -   dwm.exe \n"
            "    0      73128     C     -     -     -     -     -     -   llama-server.ex \n"
            "    0     116532   C+G    57     6     -     -     -     -   TheInvincible-W \n"
            "    0          -   C+G     -     -     -     -     -     -   -\n"
        )
        self.assertEqual(wa.parse_pmon(text), {2600: 19.0, 116532: 57.0})

    def test_pmon_empty_and_headers_only(self):
        self.assertEqual(wa.parse_pmon(""), {})
        self.assertEqual(wa.parse_pmon(None), {})
        self.assertEqual(wa.parse_pmon("# gpu pid type sm\n# Idx # C/G %\n"), {})

    def test_compute_apps_wddm_na(self):
        text = ("73128, F:\\REPOS\\llama.cpp\\llama-server.exe, [N/A]\n"
                "123, C:\\app\\foo.exe, 512")
        apps = wa.parse_gpu_apps(text)
        self.assertEqual(len(apps), 2)
        self.assertEqual(apps[0]["pid"], 73128)
        self.assertIsNone(apps[0]["vram_mib"])
        self.assertEqual(apps[1]["vram_mib"], 512.0)


class GpuProcessMemoryTest(unittest.TestCase):
    """Win32 GPU performance counters -> per-process dedicated VRAM."""

    ADAPTERS = [
        {"Name": "luid_0x00000000_0x0000000A_phys_0", "DedicatedUsage": 0},
        {"Name": "luid_0x00000004_0xABCDEF01_phys_0", "DedicatedUsage": 12785307648},
    ]
    PROCS = [
        {"Name": "pid_1234_luid_0x00000004_0xABCDEF01_phys_0", "LocalUsage": 10245918720},
        {"Name": "pid_5678_luid_0x00000004_0xABCDEF01_phys_0", "LocalUsage": 204021760},
        {"Name": "pid_1234_luid_0x00000000_0x0000000A_phys_0", "LocalUsage": 999},
        {"Name": "pid_9012_luid_0x00000004_0xABCDEF01_phys_0", "LocalUsage": 90202112},
        {"Name": "bogus", "LocalUsage": 5},
    ]

    def test_uses_the_discrete_adapter_and_local_usage(self):
        by_pid, device = wa.parse_process_local_usage(self.PROCS, self.ADAPTERS)
        self.assertEqual(device, 12785307648)
        # The game dominates; the wrong-adapter instance of the same pid is ignored.
        self.assertEqual(by_pid[1234], 9771.3)
        self.assertEqual(by_pid[5678], 194.6)
        self.assertEqual(by_pid[9012], 86.0)
        self.assertNotIn(0, by_pid)

    def test_sums_every_instance_of_a_pid_on_the_chosen_adapter(self):
        # dxgkrnl can publish more than one instance per (pid, adapter): all of
        # them are summed, instances of another physical adapter are not.
        procs = [
            {"Name": "pid_7_luid_0x00000004_0xABCDEF_phys_0", "LocalUsage": 1048576},
            {"Name": "pid_7_luid_0x00000004_0xABCDEF_phys_0", "LocalUsage": 2097152},
            {"Name": "pid_7_luid_0x00000004_0xABCDEF_phys_1", "LocalUsage": 88888888},
        ]
        adapters = [{"Name": "luid_0x00000004_0xABCDEF_phys_0", "DedicatedUsage": 1000000}]
        by_pid, _ = wa.parse_process_local_usage(procs, adapters)
        self.assertEqual(by_pid[7], 3.0)

    def test_no_adapters_or_no_data(self):
        self.assertEqual(wa.parse_process_local_usage(self.PROCS, []), ({}, 0))
        self.assertEqual(wa.parse_process_local_usage(None, None), ({}, 0))
        self.assertEqual(wa.parse_process_local_usage([None, "x"], self.ADAPTERS)[0], {})

    def test_reconciles_only_when_the_sum_stays_within_the_device_total(self):
        device = 100 * 1024 * 1024  # 100 MiB
        self.assertTrue(wa.gpu_mem_reconciles({1: 60.0, 2: 39.0}, device))
        self.assertFalse(wa.gpu_mem_reconciles({1: 90.0, 2: 40.0}, device))
        self.assertFalse(wa.gpu_mem_reconciles({}, device))
        self.assertFalse(wa.gpu_mem_reconciles({1: 1.0}, 0))

    def test_vram_mib_reaches_the_process_metrics(self):
        raw = [{"pid": 1, "ppid": 0, "name": "game.exe", "cmd": "game.exe",
                "cd": 1000.0, "um": 0, "km": 0, "ws": 1024, "user": "u"},
               {"pid": 2, "ppid": 0, "name": "other.exe", "cmd": "other.exe",
                "cd": 1000.0, "um": 0, "km": 0, "ws": 1024, "user": "u"}]
        procs, _ = wa.compute_process_metrics(
            raw, {}, dt_s=1.0, logical_count=4, total_bytes=1024 ** 3, now_ts=1.0,
            vram_mib_by_pid={1: 9742.9})
        by_pid = {p["pid"]: p for p in procs}
        self.assertEqual(by_pid[1]["vram_mib"], 9742.9)
        self.assertIsNone(by_pid[2]["vram_mib"])


class NetworkTest(unittest.TestCase):
    def test_sum_network(self):
        rows = [{"Name": "eth", "BytesReceivedPersec": 100, "BytesSentPersec": 200},
                {"Name": "wifi", "BytesReceivedPersec": 50, "BytesSentPersec": 25}]
        self.assertEqual(wa._sum_network(rows), {"rx_bps": 150.0, "tx_bps": 225.0})

    def test_sum_network_empty(self):
        self.assertEqual(wa._sum_network([]), {"rx_bps": 0.0, "tx_bps": 0.0})


class BucketizeTest(unittest.TestCase):
    def _sample(self, ts, util, temp=None):
        return {"ts": ts,
                "gpu": {"util": util, "temp": temp, "power_w": None},
                "cpu": {"util": 5, "temp_c": None},
                "memory": {"unified_used_gb": None},
                "network": {"rx_bps": 1, "tx_bps": 2},
                "disk": {"read_bps": 3, "write_bps": 4}}

    def test_peak_preserving_buckets(self):
        samples = [self._sample(0, 10), self._sample(1, 30), self._sample(2, 20)]
        out = wa._bucketize(samples, 2)
        self.assertEqual([s["ts"] for s in out], [0, 2])
        b0 = out[0]["gpu"]
        self.assertEqual(b0["util"], 20.0)        # bucket mean
        self.assertEqual(b0["util_min"], 10.0)
        self.assertEqual(b0["util_max"], 30.0)    # peak preserved
        self.assertEqual(out[1]["gpu"]["util"], 20.0)

    def test_null_metric_keys_emitted(self):
        out = wa._bucketize([self._sample(0, 10)], 1)
        cpu = out[0]["cpu"]
        self.assertIn("temp_c", cpu)
        self.assertIsNone(cpu["temp_c"])
        self.assertIsNone(cpu["temp_c_min"])
        self.assertIsNone(cpu["temp_c_max"])
        mem = out[0]["memory"]
        self.assertIn("unified_used_gb", mem)
        self.assertIsNone(mem["unified_used_gb"])
        for section, key in wa._METRIC_PATHS:
            self.assertIn(key, out[0][section], (section, key))
            self.assertIn(key + "_min", out[0][section])
            self.assertIn(key + "_max", out[0][section])


class HistorySampleTest(unittest.TestCase):
    def setUp(self):
        self._saved = (wa.history_buffer, wa.minute_buffer)
        wa.history_buffer, wa.minute_buffer = [], []

    def tearDown(self):
        wa.history_buffer, wa.minute_buffer = self._saved

    def test_push_history_records_vram_and_system_ram_as_two_series(self):
        wa._push_history({"ts": 100, "gpu": {}, "cpu": {},
                          "memory": {"system_used_gb": 20.0, "vram_used_gb": 11.0,
                                     "vram_total_gb": 22.0},
                          "network": {}, "disk": {}})
        mem = wa.history_buffer[-1]["memory"]
        self.assertEqual(mem["system_used_gb"], 20.0)
        self.assertEqual(mem["vram_used_gb"], 11.0)
        self.assertEqual(mem["vram_used_pct"], 50.0)

    def test_push_history_vram_pct_null_without_total(self):
        wa._push_history({"ts": 101, "gpu": {}, "cpu": {},
                          "memory": {"vram_used_gb": 3.0},
                          "network": {}, "disk": {}})
        mem = wa.history_buffer[-1]["memory"]
        self.assertEqual(mem["vram_used_gb"], 3.0)
        self.assertIsNone(mem["vram_used_pct"])


class HistoryWindowTest(unittest.TestCase):
    def setUp(self):
        self._saved = (wa.history_buffer, wa.minute_buffer)
        wa.history_buffer = []
        wa.minute_buffer = []

    def tearDown(self):
        wa.history_buffer, wa.minute_buffer = self._saved

    def test_fixed_window_domain(self):
        import time
        now = round(time.time())
        wa.history_buffer = [{
            "ts": now - 30,
            "gpu": {"util": 1, "temp": None, "power_w": None},
            "cpu": {"util": 2, "temp_c": None, "per_core": [1]},
            "memory": {"unified_used_gb": None},
            "network": {"rx_bps": 1, "tx_bps": 2},
            "disk": {"read_bps": 3, "write_bps": 4},
        }]
        resp = wa.history_response(300)
        self.assertEqual(resp["window_s"], 300)
        self.assertEqual(resp["start"], resp["end"] - 300)
        self.assertEqual(resp["bucket_s"], 1)
        self.assertEqual(len(resp["samples"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
