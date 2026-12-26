import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ft_lab as ft  # noqa: E402

PKG = "com.google.test"
GAME_LAYER = "SurfaceView[com.google.test/com.devrel.MainActivity]@0(BLAST)#132833"


def make_layer_block(name, total, avg, hist, header="present2present histogram is as below:", wrap=6):
    """Arma un bloque con el formato que describe la documentacion (histograma en filas envueltas)."""
    buckets = [f"{ms}ms={hist.get(ms, 0)}" for ms in range(0, 40)]
    buckets += [f"{ms}ms={hist.get(ms, 0)}" for ms in sorted(k for k in hist if k >= 40)]
    rows = ["    " + " ".join(buckets[i:i + wrap]) for i in range(0, len(buckets), wrap)]
    return "\n".join([
        f"layerName = {name}",
        f"packageName = {PKG}",
        f"totalFrames = {total}",
        "droppedFrames = 0",
        f"averageFPS = {avg}",
        header,
        *rows,
        "",
    ])


# Ejemplo numerico de la guia de Google: 1000 frames
GOOGLE_HIST = {16: 850, 33: 100, 50: 35, 66: 10, 102: 5}


def make_dump(*blocks):
    preamble = "SurfaceFlinger TimeStats:\nstatsStart = 1\nstatsEnd = 61\ntotalFrames = 99999\nmissedFrames = 1\n\n"
    return preamble + "\n".join(blocks)


class FakeAdb:
    """Responde por coincidencia de subcadena; guarda los comandos recibidos."""

    def __init__(self, rules=None):
        self.rules = rules or []
        self.commands = []

    def shell(self, command, timeout=120):
        self.commands.append(command)
        for key, value in self.rules:
            if key in command:
                result = value() if callable(value) else value
                return result if isinstance(result, tuple) else (0, result)
        return 0, ""


class ParseTests(unittest.TestCase):
    def test_google_example_percentiles(self):
        layers = ft.parse_timestats(make_dump(make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST)))
        stats = ft.summarize(ft.select_layer(layers, PKG))
        self.assertEqual(stats.total_frames, 1000)
        self.assertAlmostEqual(stats.avg_fps, 55.0)
        self.assertAlmostEqual(stats.p50_fps, 1000 / 16)
        self.assertAlmostEqual(stats.p90_fps, 1000 / 33)   # 30.3 FPS
        self.assertAlmostEqual(stats.p99_fps, 1000 / 66)   # 15.2 FPS
        self.assertAlmostEqual(stats.stutter_pct_2x, 15.0)  # frames > 32 ms: 100+35+10+5

    def test_global_total_frames_is_ignored(self):
        layers = ft.parse_timestats(make_dump(make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST)))
        self.assertEqual(layers[0].total_frames, 1000)  # no 99999

    def test_header_variant_present_to_present(self):
        block = make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST, header="presentToPresent histogram is as below:")
        layer = ft.parse_timestats(make_dump(block))[0]
        self.assertEqual(layer.histogram[33], 100)

    def test_other_histograms_do_not_pollute(self):
        extra = "post2present histogram is as below:\n    5ms=999 6ms=999\n"
        block = make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST) + extra
        layer = ft.parse_timestats(make_dump(block))[0]
        self.assertNotIn(5, {k for k, v in layer.histogram.items() if v == 999})

    def test_duplicate_layer_entries_are_merged_and_weighted(self):
        a = make_layer_block(GAME_LAYER, 600, 60.0, {16: 600})
        b = make_layer_block(GAME_LAYER, 400, 30.0, {33: 400})
        layer = ft.parse_timestats(make_dump(a, b))[0]
        self.assertEqual(layer.total_frames, 1000)
        self.assertAlmostEqual(layer.average_fps, (60 * 600 + 30 * 400) / 1000)
        self.assertEqual(layer.histogram[16], 600)
        self.assertEqual(layer.histogram[33], 400)

    def test_select_layer_filters_by_package_and_picks_most_frames(self):
        game = make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST)
        activity = make_layer_block("com.google.test/com.devrel.MainActivity#0", 20, 1.0, {16: 20})
        system = make_layer_block("com.android.systemui/StatusBar#0", 5000, 60.0, {16: 5000})
        layers = ft.parse_timestats(make_dump(activity, system, game))
        self.assertEqual(ft.select_layer(layers, PKG).name, GAME_LAYER)
        self.assertIsNone(ft.select_layer(layers, "com.otro.juego"))

    def test_summary_without_dump_average_uses_histogram(self):
        layer = ft.Layer("x", total_frames=100, histogram={20: 100})
        self.assertAlmostEqual(ft.summarize(layer).avg_fps, 50.0)

    def test_empty_histogram(self):
        stats = ft.summarize(ft.Layer("x"))
        self.assertIsNone(stats.p99_fps)
        self.assertIsNone(stats.stutter_pct_2x)


class ConfigTests(unittest.TestCase):
    def test_overlay_config_strings(self):
        self.assertEqual(ft.overlay_config(30, None), "mode=2,fps=30:mode=3,fps=30")
        self.assertEqual(ft.overlay_config(None, 0.7), "mode=2,downscaleFactor=0.7:mode=3,downscaleFactor=0.7")
        self.assertEqual(
            ft.overlay_config(60, 0.8),
            "mode=2,fps=60,downscaleFactor=0.8:mode=3,fps=60,downscaleFactor=0.8",
        )

    def test_overlay_config_validation(self):
        for bad in [(None, None), (25, None), (None, 0.05), (None, 1.5)]:
            with self.assertRaises(ValueError):
                ft.overlay_config(*bad)

    def test_parse_config_spec(self):
        self.assertEqual(ft.parse_config_spec("fps=30"), (30, None))
        self.assertEqual(ft.parse_config_spec("fps=30,downscale=0.7"), (30, 0.7))
        self.assertEqual(ft.parse_config_spec("ds=0.5"), (None, 0.5))
        with self.assertRaises(ValueError):
            ft.parse_config_spec("gpu=max")

    def test_config_label(self):
        self.assertEqual(ft.config_label(30, 0.7), "fps30+ds0.7")

    def test_package_validation_blocks_shell_injection(self):
        for bad in ["com.x; rm -rf /", "com.x && reboot", "$(id)", "", "nodots", "com..x", "com.x y"]:
            with self.assertRaises(ValueError):
                ft.validate_package(bad)
        self.assertEqual(ft.validate_package("com.supercell.clashroyale"), "com.supercell.clashroyale")


class ApplyResetTests(unittest.TestCase):
    def test_apply_backs_up_original_once_and_reset_restores_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            adb = FakeAdb([("device_config get game_overlay", "mode=2,fps=45\n")])
            self.assertTrue(ft.apply_config(adb, PKG, 30, None, "performance", out, log=lambda s: None))
            self.assertTrue(ft.apply_config(adb, PKG, None, 0.7, "performance", out, log=lambda s: None))
            gets = [c for c in adb.commands if "device_config get" in c]
            self.assertEqual(len(gets), 1)  # el original se respalda solo la primera vez
            self.assertIn(f"cmd game mode performance {PKG}", adb.commands)
            self.assertTrue(ft.reset_config(adb, PKG, out, log=lambda s: None))
            self.assertTrue(any("device_config put game_overlay com.google.test mode=2,fps=45" in c for c in adb.commands))
            self.assertIn(f"cmd game mode standard {PKG}", adb.commands)
            self.assertFalse((out / "backup" / f"{PKG}.json").exists())

    def test_reset_deletes_config_when_there_was_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            adb = FakeAdb([("device_config get game_overlay", "null\n")])
            ft.apply_config(adb, PKG, 30, None, "battery", out, log=lambda s: None)
            ft.reset_config(adb, PKG, out, log=lambda s: None)
            self.assertIn(f"device_config delete game_overlay {PKG}", adb.commands)

    def test_apply_reports_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            adb = FakeAdb([("device_config put", (1, "permission denied"))])
            logs = []
            self.assertFalse(ft.apply_config(adb, PKG, 30, None, "performance", Path(tmp), log=logs.append))
            self.assertTrue(any("permission denied" in l for l in logs))

    def test_apply_rejects_bad_package_before_running_anything(self):
        adb = FakeAdb()
        with self.assertRaises(ValueError):
            ft.apply_config(adb, "com.x; reboot", 30, None, "performance", Path("."), log=lambda s: None)
        self.assertEqual(adb.commands, [])


class MeasureTests(unittest.TestCase):
    def test_measure_collects_stats_and_temperatures(self):
        temps = iter([300, 310, 325, 340])

        def battery():
            return f"AC powered: false\nUSB powered: false\nlevel: 80\ntemperature: {next(temps)}\n"

        dump = make_dump(make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST))
        adb = FakeAdb([
            ("dumpsys battery", battery),
            ("--timestats -dump", dump),
            ("dumpsys thermalservice", "Thermal Status: 1\n"),
        ])
        logs = []
        m = ft.measure(adb, PKG, seconds=30, sample_every=10, sleep=lambda s: None, log=logs.append)
        self.assertEqual((m.temp_start, m.temp_end, m.temp_max), (30.0, 34.0, 34.0))
        self.assertEqual(m.thermal_status_end, 1)
        self.assertEqual(m.charging, False)
        self.assertAlmostEqual(m.stats.p99_fps, 1000 / 66)
        self.assertIn("dumpsys SurfaceFlinger --timestats -clear -enable", adb.commands)
        self.assertIn("dumpsys SurfaceFlinger --timestats -disable", adb.commands)

    def test_measure_warns_when_charging(self):
        adb = FakeAdb([("dumpsys battery", "USB powered: true\ntemperature: 300\n")])
        logs = []
        ft.measure(adb, PKG, seconds=10, sample_every=10, sleep=lambda s: None, log=logs.append)
        self.assertTrue(any("cargando" in l for l in logs))

    def test_measure_without_game_layer_returns_none_stats_and_top_layers(self):
        dump = make_dump(make_layer_block("com.android.systemui/StatusBar#0", 500, 60.0, {16: 500}))
        adb = FakeAdb([("--timestats -dump", dump)])
        m = ft.measure(adb, PKG, seconds=10, sample_every=10, sleep=lambda s: None, log=lambda s: None)
        self.assertIsNone(m.stats)
        self.assertEqual(m.top_layers[0][0], "com.android.systemui/StatusBar#0")


class VerdictTests(unittest.TestCase):
    def test_applies_live(self):
        self.assertIn("APLICA EN VIVO", ft.live_verdict(58.0, 30.5, 30))

    def test_did_not_apply(self):
        self.assertIn("NO APLICO", ft.live_verdict(58.0, 57.0, 30))

    def test_inconclusive_when_game_was_already_below_cap(self):
        self.assertIn("INCONCLUSO", ft.live_verdict(30.0, 29.0, 30))

    def test_no_data(self):
        self.assertIn("SIN DATOS", ft.live_verdict(None, 30.0, 30))


class ReportTests(unittest.TestCase):
    def _rows(self):
        def row(label, avg, p99, t0, t1):
            return {"package": PKG, "label": label, "avg_fps": avg, "p90_fps": avg - 5, "p99_fps": p99,
                    "stutter_pct_2x": 5, "temp_start_c": t0, "temp_end_c": t1}
        return [
            row("baseline", 50, 20, 30, 38), row("baseline", 52, 22, 31, 39),
            row("fps30", 30, 29, 30, 33), row("fps30", 30, 29, 31, 34),
        ]

    def test_aggregate_means_and_temperature_delta(self):
        stats = ft.aggregate(self._rows())
        base = stats[(PKG, "baseline")]
        self.assertEqual(base["n"], 2.0)
        self.assertAlmostEqual(base["avg_fps"], 51.0)
        self.assertAlmostEqual(base["delta_temp"], 8.0)
        self.assertAlmostEqual(stats[(PKG, "fps30")]["delta_temp"], 3.0)

    def test_format_report_shows_baseline_first_and_relative_change(self):
        text = ft.format_report(self._rows())
        lines = [l for l in text.splitlines() if l.startswith(("baseline", "fps30"))]
        self.assertTrue(lines[0].startswith("baseline"))
        self.assertIn("+38.1%", lines[1])  # P99: 20 y 22 -> 21 de base; fps30 29 -> +38.1%

    def test_csv_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runs.csv"
            ft.append_row(path, {"label": "baseline", "package": PKG, "avg_fps": 55.5})
            ft.append_row(path, {"label": "fps30", "package": PKG, "avg_fps": 30.0})
            with path.open(newline="", encoding="utf-8") as fh:
                header = next(csv.reader(fh))
            self.assertEqual(header, ft.CSV_FIELDS)
            rows = ft.load_rows(path)
            self.assertEqual([r["label"] for r in rows], ["baseline", "fps30"])
            self.assertEqual(rows[0]["temp_start_c"], "")


class DeviceTests(unittest.TestCase):
    def test_device_summary_and_warnings(self):
        props = "[ro.product.model]: [SM-A045M]\n[ro.product.manufacturer]: [samsung]\n" \
                "[ro.build.version.release]: [12]\n[ro.build.version.sdk]: [31]\n[ro.board.platform]: [exynos850]\n"
        device = ft.device_summary(FakeAdb([("getprop", props)]))
        self.assertEqual(device["model"], "SM-A045M")
        self.assertEqual(device["sdk"], "31")
        self.assertTrue(any("Android 13" in w for w in ft.compatibility_warnings(device)))
        self.assertEqual(ft.compatibility_warnings({"sdk": "34"}), [])
        self.assertTrue(ft.compatibility_warnings({"sdk": "30"}))

    def test_refresh_rates(self):
        out = "DisplayModeRecord{mode=1, fps=60.000004}\nDisplayModeRecord{mode=2, fps=90.0}\n"
        self.assertEqual(ft.refresh_rates(FakeAdb([("dumpsys display", out)])), [60, 90])


class NoiseAndForegroundTests(unittest.TestCase):
    def _row(self, label, avg):
        return {"package": PKG, "label": label, "avg_fps": avg, "p90_fps": 30, "p99_fps": 10,
                "stutter_pct_2x": 5, "temp_start_c": 30, "temp_end_c": 31}

    def test_verdict_needs_repetitions(self):
        rows = [self._row("baseline", 47), self._row("fps30", 28)]
        self.assertIn("repetir", ft.format_report(rows))

    def test_verdict_noise_vs_real_difference(self):
        rows = [self._row("baseline", 40), self._row("baseline", 44),
                self._row("chico", 41), self._row("chico", 43),
                self._row("grande", 20), self._row("grande", 22)]
        lines = {l.split()[0]: l for l in ft.format_report(rows).splitlines() if l.startswith(("chico", "grande"))}
        self.assertTrue(lines["chico"].rstrip().endswith("ruido"))
        self.assertTrue(lines["grande"].rstrip().endswith("empeora"))

    def test_baseline_picked_by_name_or_option(self):
        rows = [self._row("base-restart", 40), self._row("base-restart", 42), self._row("tope", 30), self._row("tope", 31)]
        self.assertIn("(base: base-restart)", ft.format_report(rows))
        self.assertIn("(base: tope)", ft.format_report(rows, "tope"))
        self.assertIn("sin base", ft.format_report([self._row("a", 1), self._row("b", 2)]))

    def test_empty_measurement_is_not_recorded(self):
        m = ft.Measurement(package=PKG, seconds=1, stats=None, raw_dump="x", top_layers=[("Termux", 40)],
                           temp_start=None, temp_end=None, temp_max=None, thermal_status_end=None, charging=False)
        with tempfile.TemporaryDirectory() as tmp:
            ft.record(m, "vacio", "", Path(tmp), {}, log=lambda _m: None)
            self.assertFalse((Path(tmp) / "runs.csv").exists())
            self.assertEqual(len(list((Path(tmp) / "raw").glob("*.txt"))), 1)

    def test_is_foreground(self):
        yes = FakeAdb([("mCurrentFocus", f"mCurrentFocus=Window{{1 u0 {PKG}/x.Main}}")])
        no = FakeAdb([("mCurrentFocus", "mCurrentFocus=Window{1 u0 com.termux/x.Main}")])
        self.assertTrue(ft.is_foreground(yes, PKG))
        self.assertFalse(ft.is_foreground(no, PKG))

    def test_wait_for_foreground_succeeds_after_polling(self):
        answers = iter(["com.termux", "com.termux", PKG])
        adb = FakeAdb([("mCurrentFocus", lambda: next(answers))])
        sleeps = []
        ok = ft.wait_for_foreground(adb, PKG, 30, poll=2, sleep=sleeps.append, log=lambda _m: None)
        self.assertTrue(ok)
        self.assertEqual(sleeps, [2, 2])

    def test_wait_for_foreground_times_out(self):
        adb = FakeAdb([("mCurrentFocus", "com.termux")])
        ok = ft.wait_for_foreground(adb, PKG, 6, poll=2, sleep=lambda _s: None, log=lambda _m: None)
        self.assertFalse(ok)

    def test_wait_for_foreground_rejects_bad_package(self):
        with self.assertRaises(ValueError):
            ft.wait_for_foreground(FakeAdb(), "com.x; reboot", 5, sleep=lambda _s: None)


CPUINFO = """Load: 7.1 / 6.9 / 6.5
CPU usage from 9000ms to 1000ms ago (2026-12-17 06:00:01.000 to 2026-12-17 06:00:09.000):
  41% 2100/com.catsbit.oxidesurvivalisland: 30% user + 11% kernel / faults: 5000 minor
  12% 800/system_server: 7.1% user + 4.9% kernel / faults: 900 minor
  6.5% 900/com.termux: 5% user + 1.5% kernel / faults: 10 minor
  3.2% 1200/com.whatsapp:service: 2% user + 1.2% kernel / faults: 40 minor
  2% 300/surfaceflinger: 1% user + 1% kernel
  +0.4% 3000/com.facebook.lite: 0.3% user + 0.1% kernel
  70% TOTAL: 50% user + 20% kernel + 0% iowait + 0% softirq
"""


TOP_REAL = """Tasks: 781 total,   2 running, 779 sleeping,   0 stopped,   0 zombie
  Mem:  3749312K total,  3641240K used,   108072K free,      960K buffers
 Swap:  4194300K total,  1921492K used,  2272808K free,   700024K cached
800%cpu 245%user   0%nice 111%sys 411%idle   0%iow  29%irq   5%sirq   0%host
  PID USER         PR  NI VIRT  RES  SHR S[%CPU] %MEM     TIME+ ARGS
11450 u0_a181      10 -10  40G 1.2G 512M S  157  34.5   2:17.99 com.catsbit.oxidesurvivalisland
 1122 audioserver  20   0 3.0G  12M 7.6M S 89.4   0.3 2305:27.90 android.hardware.audio.service-aidl.mediatek
12229 shell        20   0 2.0G 4.5M 3.6M R 42.1   0.1   0:00.14 top -b -n 1 -m 20
 1171 system       -3  -8 3.7G  22M  15M S 18.4   0.5 1326:25.23 surfaceflinger
   81 root         20   0    0    0    0 S 13.1   0.0 405:37.58 [kswapd0]
  193 root         RT   0    0    0    0 S  2.6   0.0  82:48.12 [signal_fence]
"""

class DiagnosticTests(unittest.TestCase):
    def test_parse_cpuinfo(self):
        p = ft.parse_cpuinfo(CPUINFO)
        self.assertEqual(p["window"], (9000, 1000))
        self.assertAlmostEqual(p["total"], 70.0)
        self.assertAlmostEqual(p["procs"]["com.catsbit.oxidesurvivalisland"], 41.0)
        self.assertAlmostEqual(p["procs"]["com.whatsapp:service"], 3.2)
        self.assertAlmostEqual(p["procs"]["com.facebook.lite"], 0.4)
        self.assertNotIn("TOTAL", p["procs"])

    def test_window_recent_filters_stale_samples(self):
        self.assertTrue(ft.window_is_recent((9000, 1000), elapsed_s=10))
        self.assertFalse(ft.window_is_recent((600000, 1000), elapsed_s=10))
        self.assertFalse(ft.window_is_recent(None, elapsed_s=10))

    def test_aggregate_dedupes_windows_and_averages(self):
        a = ft.parse_cpuinfo(CPUINFO)
        b = ft.parse_cpuinfo(CPUINFO.replace("9000ms to 1000ms", "19000ms to 11000ms").replace("41%", "45%"))
        agg = ft.aggregate_cpu([a, a, b])
        self.assertEqual(agg["n"], 2)
        self.assertAlmostEqual(agg["avg"]["com.catsbit.oxidesurvivalisland"], 43.0)
        self.assertAlmostEqual(agg["peak"]["com.catsbit.oxidesurvivalisland"], 45.0)

    def test_report_separates_game_measurement_and_apps(self):
        agg = ft.aggregate_cpu([ft.parse_cpuinfo(CPUINFO)])
        text = ft.format_cpu_report(agg, "com.catsbit.oxidesurvivalisland", {"com.whatsapp", "com.facebook.lite", "com.termux"})
        self.assertIn("El juego:                    41.0%", text)
        self.assertIn("6.5%", text)           # nuestra medicion
        self.assertIn("[app     ] com.whatsapp:service", text)
        self.assertIn("[sistema ] system_server", text)

    def test_report_without_samples(self):
        self.assertIn("Sin muestras", ft.format_cpu_report(ft.aggregate_cpu([]), PKG, []))

    def test_parse_thermal_temps(self):
        text = ("Cached temperatures:\n\tTemperature{mValue=45.5, mType=0, mName=cpu0, mStatus=0}\n"
                "\tTemperature{mValue=47.0, mType=0, mName=cpu1, mStatus=0}\n"
                "\tTemperature{mValue=38.2, mType=3, mName=skin, mStatus=0}\n"
                "\tTemperature{mValue=-1.0, mType=1, mName=gpu, mStatus=0}\n")
        t = ft.parse_thermal_temps(text)
        self.assertEqual(t, {"cpu": 47.0, "skin": 38.2, "gpu": -1.0})

    def test_parse_run_spec_and_label(self):
        self.assertEqual(ft.parse_run_spec("fps=30,clean"), (30, None, True))
        self.assertEqual(ft.parse_run_spec("clean"), (None, None, True))
        self.assertEqual(ft.parse_run_spec("downscale=0.7"), (None, 0.7, False))
        self.assertEqual(ft.run_label(30, None, True), "fps30+clean")
        self.assertEqual(ft.run_label(None, None, True), "clean")
        self.assertEqual(ft.run_label(None, None, False), "baseline")
        with self.assertRaises(ValueError):
            ft.parse_run_spec("")
        with self.assertRaises(ValueError):
            ft.parse_run_spec("cpu=9")


class CleanTests(unittest.TestCase):
    def _adb(self):
        pkgs = "\n".join(f"package:{p}" for p in [
            PKG, "com.termux", "com.termux.api", "com.whatsapp", "com.facebook.lite",
            "com.samsung.keyboard.x", "bad name; reboot",
            "com.sec.android.app.clockpackage", "com.samsung.android.calendar",
            "com.google.android.contactkeys", "com.samsung.android.dialer"])
        return FakeAdb([
            ("pm list packages -3", pkgs),
            ("default_input_method", "com.samsung.keyboard.x/.Service"),
        ])

    def test_targets_exclude_game_termux_keyboard_keep_and_protected(self):
        adb = self._adb()
        self.assertEqual(ft.clean_targets(adb, PKG, keep=["com.whatsapp"]), ["com.facebook.lite"])
        self.assertEqual(ft.clean_targets(adb, PKG), ["com.facebook.lite", "com.whatsapp"])

    def test_clean_background_only_stops_targets(self):
        adb = self._adb()
        done = ft.clean_background(adb, PKG, log=lambda _m: None)
        stops = [c for c in adb.commands if c.startswith("am force-stop")]
        self.assertEqual(sorted(stops), ["am force-stop com.facebook.lite", "am force-stop com.whatsapp"])
        self.assertEqual(done, ["com.facebook.lite", "com.whatsapp"])
        self.assertTrue(any(c == "am kill-all" for c in adb.commands))
        self.assertFalse(any(PKG in c or "termux" in c for c in stops))


class SessionTests(unittest.TestCase):
    def _rows(self, fps):
        return [{"avg_fps": f, "p99_fps": 10, "stutter_pct_2x": 5, "temp_cpu_c": 40 + i, "battery_level": 80 - i}
                for i, f in enumerate(fps)]

    def test_summary_detects_drop(self):
        s = ft.summarize_session(self._rows([50, 50, 49, 48, 40, 35, 33, 32]), window_s=60, edge_minutes=3)
        self.assertLess(s["fps_change_pct"], -10)
        self.assertEqual(s["temp_rise_c"], 7)
        self.assertEqual(s["battery_drop_pct"], 7)
        self.assertIn("CAE", ft.session_verdict(s))

    def test_summary_stable(self):
        s = ft.summarize_session(self._rows([45, 46, 45, 44, 45, 46]), window_s=60, edge_minutes=2)
        self.assertIn("estable", ft.session_verdict(s))

    def test_too_short(self):
        self.assertIsNone(ft.summarize_session(self._rows([50, 50, 50])))
        self.assertIn("demasiado corta", ft.session_verdict(None))

    def test_run_session_writes_one_row_per_window(self):
        dump = make_dump(make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST))
        adb = FakeAdb([
            ("timestats -dump", dump),
            ("dumpsys battery", "level: 77\ntemperature: 331\n"),
            ("thermalservice", "Thermal Status: 0\nTemperature{mValue=41.5, mType=0, mName=cpu, mStatus=0}"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            rows = ft.run_session(adb, PKG, minutes=3, window_s=60, out=Path(tmp), label="t",
                                  device={}, sleep=lambda _s: None, log=lambda _m: None)
            self.assertEqual(len(rows), 3)
            files = list(Path(tmp).glob("session_t_*.csv"))
            self.assertEqual(len(files), 1)
            with files[0].open(newline="", encoding="utf-8") as fh:
                data = list(csv.DictReader(fh))
            self.assertEqual(len(data), 3)
            self.assertEqual(data[0]["temp_cpu_c"], "41.5")
            self.assertEqual(data[0]["battery_level"], "77")

    def test_run_session_stops_after_three_empty_windows(self):
        adb = FakeAdb([("timestats -dump", make_dump())])
        with tempfile.TemporaryDirectory() as tmp:
            rows = ft.run_session(adb, PKG, minutes=10, window_s=60, out=Path(tmp), label="t",
                                  device={}, sleep=lambda _s: None, log=lambda _m: None)
            self.assertEqual(rows, [])
            self.assertEqual(len([c for c in adb.commands if "timestats -dump" in c]), 3)


class SyncTests(unittest.TestCase):
    def _git(self, *a, cwd=None):
        return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote = root / "remote.git"
        self._git("init", "--bare", "--quiet", str(self.remote))
        self.out = root / "lab_out"
        (self.out / "info" / "20260101-000000").mkdir(parents=True)
        (self.out / "info" / "20260101-000000" / "device.json").write_text(
            '{"manufacturer": "samsung", "model": "SM-A045M"}', encoding="utf-8")
        (self.out / "runs.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _files(self):
        return self._git("--git-dir", str(self.remote), "ls-tree", "-r", "--name-only", "lab-results").split()

    def test_device_tag_uses_model_not_serial(self):
        self.assertEqual(ft.device_tag(self.out), "samsung_SM-A045M")

    def test_first_sync_creates_branch_with_data(self):
        self.assertTrue(ft.sync_results(self.out, str(self.remote), log=lambda m: None))
        self.assertIn("data/samsung_SM-A045M/runs.csv", self._files())

    def test_second_sync_adds_new_files_and_is_idempotent(self):
        msgs = []
        ft.sync_results(self.out, str(self.remote), log=msgs.append)
        ft.sync_results(self.out, str(self.remote), log=msgs.append)
        self.assertIn("Sin cambios nuevos para sincronizar.", msgs)
        (self.out / "raw").mkdir()
        (self.out / "raw" / "x.txt").write_text("dump", encoding="utf-8")
        self.assertTrue(ft.sync_results(self.out, str(self.remote), log=lambda m: None))
        self.assertIn("data/samsung_SM-A045M/raw/x.txt", self._files())
        self.assertEqual(len(self._git("--git-dir", str(self.remote), "log", "--oneline", "lab-results").splitlines()), 2)

    def test_missing_out_dir(self):
        self.assertFalse(ft.sync_results(Path(self.tmp.name) / "nada", str(self.remote), log=lambda m: None))


class TopDiagnosticTests(unittest.TestCase):
    def test_parse_top_real_samsung_output(self):
        p = ft.parse_top(TOP_REAL)
        self.assertEqual(p["cores"], 8)
        self.assertAlmostEqual(p["idle"], 411.0)
        self.assertAlmostEqual(p["busy"], (800 - 411) / 8)
        names = {name: cpu for _pid, cpu, name in p["rows"]}
        self.assertAlmostEqual(names["com.catsbit.oxidesurvivalisland"], 157.0)
        self.assertAlmostEqual(names["android.hardware.audio.service-aidl.mediatek"], 89.4)
        self.assertAlmostEqual(names["top"], 42.1)
        self.assertIn("[kswapd0]", names)
        self.assertIn("[signal_fence]", names)

    def test_parse_top_uses_last_snapshot(self):
        first = TOP_REAL.replace("157", " 10")
        p = ft.parse_top(first + TOP_REAL)
        names = {name: cpu for _pid, cpu, name in p["rows"]}
        self.assertAlmostEqual(names["com.catsbit.oxidesurvivalisland"], 157.0)

    def test_top_sample_is_percent_of_total_and_feeds_report(self):
        smp = ft.top_to_sample(ft.parse_top(TOP_REAL))
        self.assertAlmostEqual(smp["procs"]["com.catsbit.oxidesurvivalisland"], 157.0 / 8)
        agg = ft.aggregate_cpu([smp])
        text = ft.format_cpu_report(agg, "com.catsbit.oxidesurvivalisland", set())
        self.assertIn("El juego:", text)
        self.assertIn("19.6%", text)
        self.assertIn("[medicion] top", text)  # nuestra propia lectura no se cuenta como sistema

    def test_thread_report_flags_hot_thread(self):
        snap = {"rows": [(1, 92.0, "UnityMain"), (2, 10.0, "RenderThread")]}
        text = ft.format_thread_report(ft.aggregate_threads([snap, snap]))
        self.assertIn("UnityMain#1", text)
        self.assertIn("casi al tope", text)
        cool = {"rows": [(1, 30.0, "UnityMain")]}
        self.assertIn("Ningun hilo", ft.format_thread_report(ft.aggregate_threads([cool])))
        self.assertIn("no se pudieron leer", ft.format_thread_report([]))

    def test_thread_readings_above_one_core_are_discarded(self):
        snap = {"rows": [(1, 1110.0, "mali-utility-wo"), (2, 61.0, "UnityMain"), (3, 221.0, "mali-utility-wo")]}
        threads = ft.aggregate_threads([snap])
        self.assertEqual([k for k, _a, _p in threads], ["UnityMain#2"])
        self.assertEqual(ft.count_invalid_thread_readings([snap]), 2)
        self.assertIn("bastante cargado", ft.format_thread_report(threads))

    def test_pressure_parse_and_report(self):
        psi = "some avg10=7.50 avg60=3.20 avg300=1.00 total=123\nfull avg10=1.00 avg60=0.50 avg300=0.10 total=45\n"
        p = ft.parse_pressure(psi)
        self.assertAlmostEqual(p["some_avg10"], 7.5)
        self.assertAlmostEqual(p["full_avg60"], 0.5)
        before = {"MemAvailable": 1026.0, "pswpin": 100.0, "pswpout": 200.0, "pgmajfault": 1000.0}
        after = {"MemAvailable": 742.0, "MemTotal": 3661.0, "SwapTotal": 4096.0, "SwapFree": 2200.0,
                 "pswpin": 400.0, "pswpout": 800.0, "pgmajfault": 1600.0, **p}
        text = ft.format_mem_report(before, after, 60)
        self.assertIn("presion de memoria sostenida", text)
        self.assertIn("Swap usado: 1896 MB", text)
        self.assertIn("swap out 10", text)

    def test_mem_report_without_psi(self):
        text = ft.format_mem_report({}, {"MemAvailable": 700.0, "MemTotal": 3600.0}, 60)
        self.assertIn("no la deja leer", text)

    def test_read_mem_state_tolerates_missing_files(self):
        adb = FakeAdb([("/proc/meminfo", "MemTotal: 3749312 kB\nMemAvailable: 1050000 kB\nSwapTotal: 4194300 kB\nSwapFree: 2272808 kB\n"),
                       ("/proc/pressure/memory", (1, "No such file")),
                       ("/proc/vmstat", "pswpin 5\npswpout 6\npgmajfault 7\n")])
        st = ft.read_mem_state(adb)
        self.assertAlmostEqual(st["SwapFree"], 2272808 / 1024.0)
        self.assertNotIn("some_avg10", st)
        self.assertEqual(st["pgmajfault"], 7.0)

    def test_diagnose_end_to_end_with_fake_adb(self):
        import argparse
        import tempfile
        adb = FakeAdb([("pidof", "11450\n"), ("top -H", TOP_REAL), ("top -b", TOP_REAL),
                       ("pm list packages -3", "package:com.catsbit.oxidesurvivalisland\npackage:com.whatsapp\n"),
                       ("/proc/meminfo", "MemTotal: 3749312 kB\nMemAvailable: 1050000 kB\n"),
                       ("/proc/pressure/memory", (1, "")), ("/proc/vmstat", "")])
        args = argparse.Namespace(package="com.catsbit.oxidesurvivalisland", seconds=0, interval=10,
                                  wait_game=0, settle=0, yes=True)
        with tempfile.TemporaryDirectory() as d:
            rc = ft.cmd_diagnose(adb, args, Path(d))
            self.assertEqual(rc, 0)
            files = sorted(p.name for p in next((Path(d) / "diag").iterdir()).iterdir())
        self.assertIn("resumen.txt", files)
        self.assertIn("top_01.txt", files)
        self.assertIn("top_hilos_01.txt", files)


FREQS_REAL = """cpu0 1325000 1800000
cpu1 950000 1800000
cpu2 950000 1800000
cpu3 1100000 1800000
cpu4 1100000 1800000
cpu5 1800000 1800000
cpu6 1443000 2000000
cpu7 1443000 2000000
"""


class SessionCausesTests(unittest.TestCase):
    def test_parse_cpu_freqs_real_helio_g85(self):
        f = ft.parse_cpu_freqs(FREQS_REAL)
        self.assertAlmostEqual(f["big_pct"], 100 * 1443 / 2000)
        self.assertAlmostEqual(f["big_mhz"], 1443.0)
        little = [1325, 950, 950, 1100, 1100, 1800]
        self.assertAlmostEqual(f["little_pct"], sum(100 * x / 1800 for x in little) / 6)

    def test_parse_cpu_freqs_uniform_cluster_and_garbage(self):
        f = ft.parse_cpu_freqs("cpu0 1000000 2000000\ncpu1 1000000 2000000\ncpu2   \nbasura\n")
        self.assertNotIn("big_pct", f)
        self.assertAlmostEqual(f["little_pct"], 50.0)
        self.assertEqual(ft.parse_cpu_freqs(""), {})

    def test_read_cpu_freqs_averages_samples(self):
        outs = iter([FREQS_REAL, FREQS_REAL.replace("1443000", "2000000")])
        adb = FakeAdb([("scaling_cur_freq", lambda: next(outs))])
        f = ft.read_cpu_freqs(adb, samples=2, sleep=lambda _s: None)
        self.assertAlmostEqual(f["big_pct"], (100 * 1443 / 2000 + 100) / 2)

    def _summary(self, **kw):
        base = {"fps_change_pct": -50.0}
        base.update(kw)
        return base

    def test_explain_no_drop_gives_nothing(self):
        self.assertEqual(ft.explain_drop({"fps_change_pct": -2.0}), [])
        self.assertEqual(ft.explain_drop({"fps_change_pct": None}), [])

    def test_explain_flags_frequency_drop(self):
        lines = ft.explain_drop(self._summary(cpu_big_pct_start=95.0, cpu_big_pct_end=60.0,
                                              temp_cpu_c_start=45.0, temp_cpu_c_end=60.0))
        text = "\n".join(lines)
        self.assertIn("nucleos grandes", text)
        self.assertIn("calor", text)
        self.assertIn("Temperatura de CPU", text)
        self.assertNotIn("Memoria", text)

    def test_explain_flags_memory(self):
        text = "\n".join(ft.explain_drop(self._summary(
            cpu_big_pct_start=90.0, cpu_big_pct_end=88.0, swap_used_mb_start=1200.0, swap_used_mb_end=1800.0,
            psi_some_avg10_start=1.0, psi_some_avg10_end=9.0)))
        self.assertIn("presion de memoria creciente", text)
        self.assertNotIn("nucleos grandes", text)

    def test_explain_nothing_changed_points_to_game(self):
        text = "\n".join(ft.explain_drop(self._summary(
            cpu_big_pct_start=90.0, cpu_big_pct_end=91.0, temp_cpu_c_start=50.0, temp_cpu_c_end=52.0,
            swap_used_mb_start=1500.0, swap_used_mb_end=1550.0)))
        self.assertIn("apunta al propio juego", text)

    def test_summary_carries_trends(self):
        rows = [{"avg_fps": f, "p99_fps": 10, "stutter_pct_2x": 5, "temp_cpu_c": 40 + i, "battery_level": 80,
                 "cpu_big_pct": 100 - 5 * i, "swap_used_mb": 1000 + 100 * i}
                for i, f in enumerate([50, 48, 40, 30, 22, 20])]
        s = ft.summarize_session(rows, window_s=60, edge_minutes=2)
        self.assertAlmostEqual(s["cpu_big_pct_start"], 97.5)
        self.assertAlmostEqual(s["cpu_big_pct_end"], 77.5)
        self.assertAlmostEqual(s["swap_used_mb_end"], 1450.0)
        self.assertIsNone(s["psi_some_avg10_start"])

    def test_run_session_records_cpu_and_memory(self):
        dump = make_dump(make_layer_block(GAME_LAYER, 1000, 55.0, GOOGLE_HIST))
        vm = iter([f"pswpin 0\npswpout {n * 600}\npgmajfault {n * 300}\n" for n in range(10)])
        adb = FakeAdb([
            ("timestats -dump", dump),
            ("dumpsys battery", "level: 77\ntemperature: 331\n"),
            ("thermalservice", "Thermal Status: 0\nTemperature{mValue=41.5, mType=0, mName=cpu, mStatus=0}"),
            ("scaling_cur_freq", FREQS_REAL),
            ("/proc/meminfo", "MemTotal: 3749312 kB\nMemAvailable: 700000 kB\nSwapTotal: 4194300 kB\nSwapFree: 2400000 kB\n"),
            ("/proc/pressure/memory", "some avg10=6.00 avg60=3.00 avg300=1.00 total=1\nfull avg10=1.00 avg60=1.00 avg300=1.00 total=1\n"),
            ("/proc/vmstat", lambda: next(vm)),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            rows = ft.run_session(adb, PKG, minutes=2, window_s=60, out=Path(tmp), label="t",
                                  device={}, sleep=lambda _s: None, log=lambda _m: None)
            self.assertEqual(len(rows), 2)
            r = rows[0]
            self.assertAlmostEqual(r["cpu_big_pct"], 72.2, places=1)
            self.assertEqual(r["mem_avail_mb"], 684)
            self.assertEqual(r["swap_used_mb"], 1752)
            self.assertAlmostEqual(r["psi_some_avg10"], 6.0)
            self.assertIsNotNone(r["swap_out_pps"])
            with next(Path(tmp).glob("session_t_*.csv")).open(newline="", encoding="utf-8") as fh:
                data = list(csv.DictReader(fh))
            self.assertEqual(data[0]["cpu_big_mhz"], "1443")

    def test_append_row_fields_rotates_old_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.csv"
            ft.append_row_fields(path, ["a", "b"], {"a": 1, "b": 2})
            ft.append_row_fields(path, ["a", "b", "c"], {"a": 1, "b": 2, "c": 3})
            with path.open(newline="", encoding="utf-8") as fh:
                self.assertEqual(list(csv.DictReader(fh))[0]["c"], "3")
            self.assertEqual(len(list(Path(tmp).glob("sessions.viejo-*.csv"))), 1)

    def test_session_report_explains_drop(self):
        row = {"label": "normal", "clean": "False", "minutes": "15", "fps_start": "43", "fps_end": "18",
               "fps_change_pct": "-58", "avg_fps": "25", "p99_fps": "7", "stutter_pct_2x": "5",
               "temp_rise_c": "3", "battery_drop_pct": "2", "device": "samsung SM-A055M",
               "cpu_big_pct_start": "95", "cpu_big_pct_end": "55"}
        text = ft.format_session_report([row])
        self.assertIn("Por que cayo 'normal'", text)
        self.assertIn("nucleos grandes", text)


class AbLiveTests(unittest.TestCase):
    def test_bootstrap_is_deterministic_and_brackets_mean(self):
        vals = [4.0, 6.0, 5.0, 7.0, 3.0, 5.5]
        a = ft.bootstrap_ci(vals)
        self.assertEqual(a, ft.bootstrap_ci(vals))
        mean, lo, hi = a
        self.assertAlmostEqual(mean, sum(vals) / len(vals))
        self.assertLess(lo, mean)
        self.assertGreater(hi, mean)

    def test_verdict_clear_improvement(self):
        pairs = [(55.0, 50.0), (56.0, 50.5), (54.5, 49.5), (55.5, 50.0), (56.5, 51.0), (55.0, 50.0)]
        v = ft.paired_verdict(pairs, margin_pct=5.0)
        self.assertTrue(v["verdict"].startswith("MEJORA"))
        self.assertEqual(v["wins"], 6)
        self.assertGreaterEqual(v["ci_low_pct"], 5.0)

    def test_verdict_small_improvement_below_margin(self):
        pairs = [(51.5, 50.0), (51.0, 50.0), (51.8, 50.0), (51.2, 50.0), (51.4, 50.0), (51.6, 50.0)]
        v = ft.paired_verdict(pairs, margin_pct=5.0)
        self.assertTrue(v["verdict"].startswith("mejora pequena"))

    def test_verdict_no_effect(self):
        pairs = [(50.0, 50.0), (50.5, 50.0), (49.5, 50.0), (50.0, 50.5), (50.2, 50.0), (49.8, 50.0)]
        v = ft.paired_verdict(pairs, margin_pct=5.0)
        self.assertTrue(v["verdict"].startswith("sin efecto"))

    def test_verdict_worse(self):
        pairs = [(45.0, 50.0), (44.0, 50.0), (46.0, 51.0), (45.5, 50.0), (44.5, 50.0), (45.0, 50.5)]
        self.assertTrue(ft.paired_verdict(pairs)["verdict"].startswith("EMPEORA"))

    def test_verdict_inconclusive_when_wide(self):
        pairs = [(60.0, 40.0), (35.0, 50.0), (55.0, 45.0), (30.0, 50.0), (58.0, 42.0), (33.0, 51.0)]
        self.assertTrue(ft.paired_verdict(pairs)["verdict"].startswith("no concluyente"))

    def test_verdict_needs_min_pairs(self):
        v = ft.paired_verdict([(50.0, 50.0)] * 3)
        self.assertTrue(v["verdict"].startswith("repetir"))
        self.assertIsNone(v["mean_rel_pct"])

    def _fake(self, fps_on=55.0, fps_off=50.0, lever_reply=None):
        state = {"on": False}

        def lever_on():
            state["on"] = True
            return lever_reply if lever_reply is not None else (0, "")

        def lever_off():
            state["on"] = False
            return (0, "")

        def dump():
            return make_dump(make_layer_block(GAME_LAYER, 1000, fps_on if state["on"] else fps_off, GOOGLE_HIST))

        adb = FakeAdb([
            ("enabled true", lever_on), ("enabled false", lever_off),
            ("timestats -dump", dump),
            ("dumpsys battery", "level: 77\ntemperature: 331\n"),
            ("thermalservice", "Thermal Status: 0\nTemperature{mValue=41.5, mType=0, mName=cpu, mStatus=0}"),
            ("scaling_cur_freq", FREQS_REAL),
            ("/proc/meminfo", "MemTotal: 3749312 kB\nMemAvailable: 700000 kB\nSwapTotal: 4194300 kB\nSwapFree: 2400000 kB\n"),
        ])
        return adb

    def _levers(self, adb):
        return [("ON" if "true" in c else "OFF") for c in adb.commands if "set-fixed-performance-mode-enabled" in c]

    def test_run_alternates_order_each_pair_and_restores_off(self):
        adb = self._fake(55.0, 50.0)
        with tempfile.TemporaryDirectory() as tmp:
            v = ft.run_ab_live(adb, PKG, "fixed-perf", pairs=6, window_s=60, out=Path(tmp), label="t",
                               sleep=lambda _s: None, log=lambda _m: None)
            files = list(Path(tmp).glob("ablive_t_*.csv"))
            with files[0].open(newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
        seq = self._levers(adb)
        self.assertEqual(seq[0], "OFF")            # arranca en OFF
        self.assertEqual(seq[-1], "OFF")           # y termina en OFF
        self.assertEqual(seq[1:5], ["OFF", "ON", "ON", "OFF"])  # par 1: OFF-ON, par 2: ON-OFF
        self.assertEqual(len(rows), 12)
        self.assertEqual([r["state"] for r in rows[:4]], ["OFF", "ON", "ON", "OFF"])
        self.assertTrue(v["verdict"].startswith("MEJORA"))
        self.assertEqual(v["pairs"], 6)

    def test_lever_failure_aborts_and_still_restores(self):
        adb = self._fake(lever_reply=(0, "Exception: Unknown command"))
        with tempfile.TemporaryDirectory() as tmp:
            v = ft.run_ab_live(adb, PKG, "fixed-perf", pairs=4, window_s=60, out=Path(tmp), label="t",
                               sleep=lambda _s: None, log=lambda _m: None)
        self.assertIsNone(v["mean_rel_pct"])
        self.assertIn("fallo", v["aborted"])
        self.assertEqual(self._levers(adb)[-1], "OFF")

    def test_no_game_data_aborts_after_three_windows_and_restores(self):
        adb = FakeAdb([("timestats -dump", make_dump())])
        with tempfile.TemporaryDirectory() as tmp:
            v = ft.run_ab_live(adb, PKG, "fixed-perf", pairs=6, window_s=60, out=Path(tmp), label="t",
                               sleep=lambda _s: None, log=lambda _m: None)
        self.assertIn("3 ventanas", v["aborted"])
        self.assertEqual(self._levers(adb)[-1], "OFF")

    def test_keyboard_interrupt_restores_off(self):
        adb = self._fake()
        calls = {"n": 0}

        def boom(_s):
            calls["n"] += 1
            if calls["n"] > 6:
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as tmp:
            v = ft.run_ab_live(adb, PKG, "fixed-perf", pairs=6, window_s=60, out=Path(tmp), label="t",
                               sleep=boom, log=lambda _m: None)
        self.assertIn("interrumpido", v["aborted"])
        self.assertEqual(self._levers(adb)[-1], "OFF")

    def test_unknown_lever_is_rejected(self):
        with self.assertRaises(ValueError):
            ft.run_ab_live(FakeAdb(), PKG, "inventada", 2, 60, Path("/tmp/x"), "t")

    def test_cmd_ab_live_writes_summary(self):
        import argparse
        adb = self._fake(55.0, 50.0)
        args = argparse.Namespace(package=PKG, lever="fixed-perf", pairs=4, window=60, margin=5.0, label="x",
                                  wait_game=0, settle=0, yes=True)
        with tempfile.TemporaryDirectory() as tmp:
            rc = ft.cmd_ab_live(adb, args, Path(tmp), sleep=lambda _s: None)
            self.assertEqual(rc, 0)
            with (Path(tmp) / "ablive.csv").open(newline="", encoding="utf-8") as fh:
                row = list(csv.DictReader(fh))[0]
        self.assertEqual(row["lever"], "fixed-perf")
        self.assertTrue(row["verdict"].startswith("MEJORA"))


class ProbeTests(unittest.TestCase):
    GETPROP = ("[ro.product.manufacturer]: [samsung]\n[ro.product.model]: [SM-A055M]\n"
               "[ro.build.version.release]: [15]\n[ro.build.version.sdk]: [35]\n"
               "[ro.board.platform]: [mt6768]\n[ro.build.version.oneui]: [70000]\n"
               "[ro.serialno]: [R8SECRET123]\n")
    THERMAL = "Temperature{mValue=58.6, mType=0, mName=cpu0, mStatus=0}\nTemperature{mValue=44.0, mType=3, mName=skin, mStatus=0}"

    def _adb(self):
        return FakeAdb([
            ("getprop", self.GETPROP),
            ("dumpsys display", "mode {fps=60.000004}"),
            ("dumpsys game", "GameManagerService ..."),
            ("cmd game help", "Game manager commands: ..."),
            ("dumpsys thermalservice", self.THERMAL),
            ("thermal_zone0", (1, "cat: /sys/class/thermal/thermal_zone0/temp: Permission denied")),
            ("scaling_cur_freq", FREQS_REAL),
            ("/proc/pressure/memory", "some avg10=9.2 avg60=5.8 avg300=1.0 total=1\nfull avg10=1.0 avg60=0.5 avg300=0.1 total=1"),
            ("top -b", "  PID USER  PR  %CPU\n 1 root 20 5.0"),
            ("--timestats", "statsStart = 0"),
            ("cmd power help", "  set-fixed-performance-mode-enabled [true|false]"),
            ("dumpsys battery", "  level: 80"),
            ("device_config", "game_overlay/pkg=mode=2"),
        ])

    def test_classify_states(self):
        self.assertEqual(ft.classify_probe(1, "cat: x: Permission denied"), "permission_denied")
        self.assertEqual(ft.classify_probe(255, "cmd: Can't find service: nada"), "unsupported")
        self.assertEqual(ft.classify_probe(0, "   "), "empty")
        self.assertEqual(ft.classify_probe(0, "texto raro", parser=lambda t: False), "wrong_format")
        self.assertEqual(ft.classify_probe(0, "bien", parser=lambda t: True), "ok")
        self.assertEqual(ft.classify_probe(124, "timeout"), "error")
        self.assertEqual(ft.classify_probe(1, "algo"), "error")

    def test_probe_matrix_on_samsung_like_device(self):
        r = ft.run_probe(self._adb())
        caps = r["capabilities"]
        self.assertEqual(caps["thermal_sysfs"]["state"], "permission_denied")
        self.assertEqual(caps["thermal_service"]["state"], "ok")
        self.assertEqual(caps["cpu_freq"]["state"], "ok")
        self.assertEqual(caps["psi_memory"]["state"], "ok")
        self.assertEqual(caps["power_cmd"]["state"], "ok")
        self.assertEqual(r["device"]["refresh_rates_hz"], [60])
        self.assertEqual(r["device"]["oem_layer"], ["Samsung One UI"])
        self.assertEqual(r["device"]["cpu_clusters"], 2)
        self.assertEqual(r["levers"]["game_mode_interventions"], "expected")
        self.assertEqual(r["levers"]["fixed_performance_mode"], "available")

    def test_probe_does_not_store_serial_number(self):
        r = ft.run_probe(self._adb())
        self.assertNotIn("R8SECRET123", json.dumps(r))

    def test_probe_on_old_android_is_partial_or_none(self):
        adb = FakeAdb([("getprop", "[ro.product.model]: [X]\n[ro.build.version.sdk]: [30]\n"),
                       ("cmd game help", (255, "Can't find service: game"))])
        r = ft.run_probe(adb)
        self.assertEqual(r["levers"]["game_mode_interventions"], "not_expected")
        self.assertEqual(r["capabilities"]["game_cmd"]["state"], "unsupported")

    def test_cmd_probe_writes_json_and_formats(self):
        import argparse
        with tempfile.TemporaryDirectory() as tmp:
            rc = ft.cmd_probe(self._adb(), argparse.Namespace(), Path(tmp))
            files = list(Path(tmp).glob("probe/*/probe.json"))
            self.assertEqual(rc, 0)
            self.assertEqual(len(files), 1)
            self.assertEqual(json.loads(files[0].read_text(encoding="utf-8"))["device"]["model"], "SM-A055M")


class AdbOnlineTests(unittest.TestCase):
    def test_online_and_offline(self):
        self.assertTrue(ft.adb_online(FakeAdb([("echo ft_ok", "ft_ok\n")])))
        self.assertFalse(ft.adb_online(FakeAdb([("echo ft_ok", (1, "adb: no devices/emulators found"))])))

    def test_foreground_timeout_reports_disconnected_adb(self):
        msgs = []
        adb = FakeAdb([("echo ft_ok", (1, "adb: no devices/emulators found"))])
        ok = ft.wait_for_foreground(adb, PKG, timeout=2, poll=1, sleep=lambda _s: None, log=msgs.append)
        self.assertFalse(ok)
        self.assertIn("adb se desconecto", "\n".join(msgs))

    def test_foreground_timeout_when_adb_alive_blames_game(self):
        msgs = []
        adb = FakeAdb([("echo ft_ok", "ft_ok\n")])
        ft.wait_for_foreground(adb, PKG, timeout=2, poll=1, sleep=lambda _s: None, log=msgs.append)
        self.assertIn("no aparecio en primer plano", "\n".join(msgs))

    def test_main_stops_early_without_device(self):
        import io, contextlib
        buf = io.StringIO()
        orig = ft.Adb
        class Dead:
            def __init__(self, *a, **k): pass
            def shell(self, c, timeout=120): return 1, "adb: no devices/emulators found"
        ft.Adb = Dead
        try:
            with contextlib.redirect_stdout(buf):
                rc = ft.main(["info"])
        finally:
            ft.Adb = orig
        self.assertEqual(rc, 3)
        self.assertIn("adb devices", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
