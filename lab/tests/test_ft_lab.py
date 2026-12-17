import csv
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


if __name__ == "__main__":
    unittest.main()
