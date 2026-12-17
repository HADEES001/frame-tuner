#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FrameTuner Lab (Fase 0).

Laboratorio para comprobar, en un celular real, tres cosas:
  1. Que se puede medir FPS (promedio, P90, P99) de un juego de terceros sin root,
     usando `dumpsys SurfaceFlinger --timestats`.
  2. Que las intervenciones oficiales de Game Mode (tope de FPS y reduccion de
     resolucion) se aplican sobre ese juego.
  3. Cuanto cambian FPS, estabilidad y temperatura al aplicarlas.

Usa solo la biblioteca estandar de Python y `adb`. Los comandos que ejecuta son
los mismos que despues ejecutaria la app con Shizuku (mismos permisos de shell),
asi que lo que se aprenda aca vale para la app.

No toca archivos del juego ni inyecta nada: solo comandos de sistema documentados.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import shlex
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
ALLOWED_FPS = (30, 40, 45, 60, 90, 120)

CSV_FIELDS = [
    "timestamp", "label", "package", "config", "seconds", "layer",
    "total_frames", "avg_fps", "p50_fps", "p90_fps", "p99_fps",
    "stutter_pct_2x", "temp_start_c", "temp_end_c", "temp_max_c",
    "thermal_status_end", "charging", "android_sdk", "device",
]


# --------------------------------------------------------------------------
# adb
# --------------------------------------------------------------------------

class Adb:
    """Envoltorio minimo de `adb shell`."""

    def __init__(self, serial: Optional[str] = None, adb_bin: str = "adb"):
        self.serial = serial
        self.adb_bin = adb_bin

    def shell(self, command: str, timeout: int = 120) -> Tuple[int, str]:
        argv = [self.adb_bin]
        if self.serial:
            argv += ["-s", self.serial]
        argv += ["shell", command]
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, errors="replace", timeout=timeout
            )
        except FileNotFoundError:
            raise SystemExit("No encontre 'adb'. Instala Android platform-tools y proba de nuevo.")
        except subprocess.TimeoutExpired:
            return 124, "timeout"
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def validate_package(package: str) -> str:
    """El nombre de paquete se interpola en comandos de shell: se valida estricto."""
    if not PKG_RE.match(package or ""):
        raise ValueError(f"Nombre de paquete invalido: {package!r}")
    return package


# --------------------------------------------------------------------------
# Parseo de timestats
# --------------------------------------------------------------------------

_LAYER_RE = re.compile(r"^\s*layerName\s*=\s*(.+?)\s*$")
_TOTAL_RE = re.compile(r"^\s*totalFrames\s*=\s*(\d+)")
_AVG_RE = re.compile(r"^\s*averageFPS\s*=\s*([0-9]+(?:\.[0-9]+)?)")
_HIST_HEADER = re.compile(r"present\s*(?:2|to)\s*present\s+histogram", re.I)
_TOKEN = re.compile(r"(\d+)ms=(\d+)")


@dataclass
class Layer:
    name: str
    total_frames: int = 0
    histogram: Dict[int, int] = field(default_factory=dict)
    fps_weighted: float = 0.0
    fps_weight: int = 0

    @property
    def average_fps(self) -> Optional[float]:
        return self.fps_weighted / self.fps_weight if self.fps_weight else None


def _read_histogram(lines: List[str], start: int, layer: Layer) -> int:
    """Lee las filas `0ms=0 1ms=3 ...` que siguen al encabezado. Devuelve el indice siguiente."""
    j = start
    got = False
    while j < len(lines):
        row = lines[j]
        tokens = _TOKEN.findall(row)
        leftover = _TOKEN.sub("", row).strip()
        if tokens and not leftover:
            for ms, count in tokens:
                layer.histogram[int(ms)] = layer.histogram.get(int(ms), 0) + int(count)
            got = True
        elif not got and not row.strip():
            pass  # linea en blanco antes de los datos
        else:
            break
        j += 1
    return j


def parse_timestats(text: str) -> List[Layer]:
    """Extrae por capa: frames totales, FPS promedio y el histograma present-to-present.

    Si una capa aparece varias veces (p. ej. por rango de refresco) se combinan.
    Lo que viene antes de la primera `layerName` (totales globales) se ignora.
    """
    layers: Dict[str, Layer] = {}
    current: Optional[Layer] = None
    block_total = 0
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _LAYER_RE.match(line)
        if m:
            current = layers.setdefault(m.group(1), Layer(m.group(1)))
            block_total = 0
            i += 1
            continue
        if current is not None:
            m = _TOTAL_RE.match(line)
            if m:
                block_total = int(m.group(1))
                current.total_frames += block_total
                i += 1
                continue
            m = _AVG_RE.match(line)
            if m:
                if block_total:
                    current.fps_weighted += float(m.group(1)) * block_total
                    current.fps_weight += block_total
                i += 1
                continue
            if _HIST_HEADER.search(line):
                i = _read_histogram(lines, i + 1, current)
                continue
        i += 1
    return list(layers.values())


def select_layer(layers: List[Layer], package: str) -> Optional[Layer]:
    """La capa del juego: la del paquete con mas frames (suele ser el SurfaceView)."""
    candidates = [l for l in layers if package in l.name and l.total_frames > 0]
    return max(candidates, key=lambda l: l.total_frames) if candidates else None


# --------------------------------------------------------------------------
# Estadisticas de frames
# --------------------------------------------------------------------------

def percentile_ms(hist: Dict[int, int], pct: float) -> Optional[int]:
    """Tiempo de frame (ms) por debajo del cual cae `pct`% de los frames."""
    total = sum(hist.values())
    if total <= 0:
        return None
    target = total * pct / 100.0
    cumulative = 0
    for ms in sorted(hist):
        cumulative += hist[ms]
        if cumulative >= target:
            return ms
    return max(hist)


def ms_to_fps(ms: Optional[int]) -> Optional[float]:
    return None if ms is None else 1000.0 / max(ms, 1)


@dataclass
class FrameStats:
    layer: str
    total_frames: int
    avg_fps: Optional[float]
    p50_fps: Optional[float]
    p90_fps: Optional[float]
    p99_fps: Optional[float]
    stutter_pct_2x: Optional[float]


def summarize(layer: Layer) -> FrameStats:
    """P90/P99 FPS = FPS equivalente al tiempo de frame que supera el 90%/99% de los frames.

    stutter_pct_2x = % de frames cuyo tiempo supera 2 veces el tiempo mediano.
    """
    hist = {ms: c for ms, c in layer.histogram.items() if c}
    total = sum(hist.values())
    avg = layer.average_fps
    if avg is None and total:
        mean_ms = sum(max(ms, 1) * c for ms, c in hist.items()) / total
        avg = 1000.0 / mean_ms
    median_ms = percentile_ms(hist, 50)
    stutter = None
    if median_ms is not None and total:
        slow = sum(c for ms, c in hist.items() if ms > 2 * median_ms)
        stutter = 100.0 * slow / total
    return FrameStats(
        layer=layer.name,
        total_frames=layer.total_frames,
        avg_fps=avg,
        p50_fps=ms_to_fps(median_ms),
        p90_fps=ms_to_fps(percentile_ms(hist, 90)),
        p99_fps=ms_to_fps(percentile_ms(hist, 99)),
        stutter_pct_2x=stutter,
    )


# --------------------------------------------------------------------------
# Lecturas del dispositivo
# --------------------------------------------------------------------------

def read_battery(adb) -> Dict[str, object]:
    rc, out = adb.shell("dumpsys battery")
    result: Dict[str, object] = {"temp_c": None, "level": None, "charging": None}
    if rc != 0:
        return result
    m = re.search(r"temperature:\s*(-?\d+)", out)
    if m:
        result["temp_c"] = int(m.group(1)) / 10.0
    m = re.search(r"level:\s*(\d+)", out)
    if m:
        result["level"] = int(m.group(1))
    powered = re.findall(r"(?:AC|USB|Wireless|Dock) powered:\s*(true|false)", out)
    if powered:
        result["charging"] = any(p == "true" for p in powered)
    return result


def read_thermal_status(adb) -> Optional[int]:
    rc, out = adb.shell("dumpsys thermalservice")
    m = re.search(r"Thermal Status:\s*(\d+)", out)
    return int(m.group(1)) if (rc == 0 and m) else None


def read_props(adb) -> Dict[str, str]:
    rc, out = adb.shell("getprop")
    return dict(re.findall(r"\[([^\]]+)\]: \[([^\]]*)\]", out)) if rc == 0 else {}


def device_summary(adb) -> Dict[str, str]:
    props = read_props(adb)
    return {
        "manufacturer": props.get("ro.product.manufacturer", ""),
        "model": props.get("ro.product.model", ""),
        "android": props.get("ro.build.version.release", ""),
        "sdk": props.get("ro.build.version.sdk", ""),
        "soc": props.get("ro.soc.model") or props.get("ro.board.platform", ""),
        "hardware": props.get("ro.hardware", ""),
    }


def refresh_rates(adb) -> List[int]:
    rc, out = adb.shell("dumpsys display")
    if rc != 0:
        return []
    return sorted({round(float(x)) for x in re.findall(r"\bfps=(\d+(?:\.\d+)?)", out)})


def compatibility_warnings(device: Dict[str, str]) -> List[str]:
    warnings: List[str] = []
    sdk = int(device["sdk"]) if device.get("sdk", "").isdigit() else None
    if sdk is None:
        warnings.append("No pude leer la version de Android.")
    elif sdk < 31:
        warnings.append("Game Mode requiere Android 12 (API 31) o superior: aca no va a funcionar.")
    elif sdk < 33:
        warnings.append(
            "Android 12: las intervenciones de Game Mode solo existen en algunos equipos "
            "y el tope de FPS requiere Android 13 (API 33). Puede no aplicar."
        )
    return warnings


# --------------------------------------------------------------------------
# Medicion
# --------------------------------------------------------------------------

@dataclass
class Measurement:
    package: str
    seconds: int
    stats: Optional[FrameStats]
    raw_dump: str
    top_layers: List[Tuple[str, int]]
    temp_start: Optional[float]
    temp_end: Optional[float]
    temp_max: Optional[float]
    thermal_status_end: Optional[int]
    charging: Optional[bool]


def is_foreground(adb, package: str) -> bool:
    """True si el paquete tiene el foco en pantalla (ventana enfocada o app enfocada)."""
    rc, out = adb.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
    return rc == 0 and package in out


def wait_for_foreground(
    adb,
    package: str,
    timeout: int,
    poll: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> bool:
    """Espera hasta `timeout` segundos a que el juego este en primer plano."""
    validate_package(package)
    waited = 0.0
    while True:
        if is_foreground(adb, package):
            return True
        if waited >= timeout:
            log(f"  El juego no aparecio en primer plano tras {timeout}s.")
            return False
        sleep(poll)
        waited += poll


def measure(
    adb,
    package: str,
    seconds: int,
    sample_every: int = 10,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> Measurement:
    validate_package(package)
    first = read_battery(adb)
    if first.get("charging"):
        log("  Aviso: el celu esta cargando; el calor extra puede distorsionar la medicion.")
    rc, out = adb.shell("dumpsys SurfaceFlinger --timestats -clear -enable")
    if rc != 0:
        log(f"  Aviso: no pude activar timestats (codigo {rc}): {out.strip()[:200]}")

    temps: List[float] = []
    if first.get("temp_c") is not None:
        temps.append(float(first["temp_c"]))  # type: ignore[arg-type]
    elapsed = 0
    while elapsed < seconds:
        step = min(sample_every, seconds - elapsed)
        sleep(step)
        elapsed += step
        t = read_battery(adb).get("temp_c")
        if t is not None:
            temps.append(float(t))  # type: ignore[arg-type]

    _, dump = adb.shell("dumpsys SurfaceFlinger --timestats -dump", timeout=120)
    adb.shell("dumpsys SurfaceFlinger --timestats -disable")

    layers = parse_timestats(dump)
    layer = select_layer(layers, package)
    top = sorted(((l.name, l.total_frames) for l in layers), key=lambda x: -x[1])[:5]
    return Measurement(
        package=package,
        seconds=seconds,
        stats=summarize(layer) if layer else None,
        raw_dump=dump,
        top_layers=top,
        temp_start=temps[0] if temps else None,
        temp_end=temps[-1] if temps else None,
        temp_max=max(temps) if temps else None,
        thermal_status_end=read_thermal_status(adb),
        charging=first.get("charging"),  # type: ignore[arg-type]
    )


def fmt(value: Optional[float], digits: int = 1) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def summary_line(label: str, m: Measurement) -> str:
    s = m.stats
    if s is None:
        return f"  [{label}] sin datos de frames para {m.package}"
    return (
        f"  [{label}] {s.total_frames} frames | prom {fmt(s.avg_fps)} FPS | "
        f"P90 {fmt(s.p90_fps)} | P99 {fmt(s.p99_fps)} | tirones {fmt(s.stutter_pct_2x)}% | "
        f"temp {fmt(m.temp_start)}->{fmt(m.temp_end)} C"
    )


def _safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.+-]", "_", text)


def _stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def append_row(path: Path, row: Dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in CSV_FIELDS})


def record(
    m: Measurement,
    label: str,
    config: str,
    out: Path,
    device: Dict[str, str],
    log: Callable[[str], None] = print,
) -> Dict[str, object]:
    """Guarda el dump crudo y agrega una fila a runs.csv."""
    stamp = _stamp()
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / f"{stamp}-{_safe(label)}.txt").write_text(m.raw_dump, encoding="utf-8")
    s = m.stats
    row: Dict[str, object] = {
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
        "label": label,
        "package": m.package,
        "config": config,
        "seconds": m.seconds,
        "layer": s.layer if s else "",
        "total_frames": s.total_frames if s else 0,
        "avg_fps": None if not s or s.avg_fps is None else round(s.avg_fps, 2),
        "p50_fps": None if not s or s.p50_fps is None else round(s.p50_fps, 2),
        "p90_fps": None if not s or s.p90_fps is None else round(s.p90_fps, 2),
        "p99_fps": None if not s or s.p99_fps is None else round(s.p99_fps, 2),
        "stutter_pct_2x": None if not s or s.stutter_pct_2x is None else round(s.stutter_pct_2x, 2),
        "temp_start_c": m.temp_start,
        "temp_end_c": m.temp_end,
        "temp_max_c": m.temp_max,
        "thermal_status_end": m.thermal_status_end,
        "charging": m.charging,
        "android_sdk": device.get("sdk", ""),
        "device": f"{device.get('manufacturer', '')} {device.get('model', '')}".strip(),
    }
    if s is not None:
        append_row(out / "runs.csv", row)
    log(summary_line(label, m))
    if s is None:
        log("  Medicion vacia: no se guarda en runs.csv (el dump crudo queda en raw/).")
        log("  No encontre la capa del juego. Capas con mas frames en el dump:")
        for name, frames in m.top_layers:
            log(f"    {frames:>7}  {name}")
        log("  Revisa que el juego este en primer plano, o mira el dump crudo en lab_out/raw/.")
    return row


# --------------------------------------------------------------------------
# Intervenciones de Game Mode
# --------------------------------------------------------------------------

MODE_NAMES = {"performance": 2, "battery": 3}


def overlay_config(fps: Optional[int], downscale: Optional[float]) -> str:
    """Valor para `device_config put game_overlay <pkg> <valor>` (modos 2 y 3)."""
    if fps is None and downscale is None:
        raise ValueError("Hace falta al menos fps o downscale.")
    if fps is not None and fps not in ALLOWED_FPS:
        raise ValueError(f"fps debe ser uno de {ALLOWED_FPS}")
    if downscale is not None and not (0.1 <= downscale <= 1.0):
        raise ValueError("downscale debe estar entre 0.1 y 1.0")
    parts = []
    if fps is not None:
        parts.append(f"fps={fps}")
    if downscale is not None:
        parts.append(f"downscaleFactor={downscale:g}")
    body = ",".join(parts)
    return ":".join(f"mode={m},{body}" for m in (2, 3))


def parse_config_spec(spec: str) -> Tuple[Optional[int], Optional[float]]:
    """'fps=30,downscale=0.7' -> (30, 0.7)."""
    fps: Optional[int] = None
    downscale: Optional[float] = None
    for part in spec.split(","):
        key, _, value = part.strip().partition("=")
        if key == "fps":
            fps = int(value)
        elif key in ("downscale", "ds"):
            downscale = float(value)
        else:
            raise ValueError(f"Parametro desconocido en {spec!r}: {key!r}")
    overlay_config(fps, downscale)  # valida
    return fps, downscale


def config_label(fps: Optional[int], downscale: Optional[float]) -> str:
    parts = []
    if fps is not None:
        parts.append(f"fps{fps}")
    if downscale is not None:
        parts.append(f"ds{downscale:g}")
    return "+".join(parts)


def get_overlay(adb, package: str) -> Optional[str]:
    rc, out = adb.shell(f"device_config get game_overlay {package}")
    out = out.strip()
    return None if (rc != 0 or out in ("", "null")) else out


def apply_config(
    adb,
    package: str,
    fps: Optional[int],
    downscale: Optional[float],
    mode: str,
    out: Path,
    log: Callable[[str], None] = print,
) -> bool:
    validate_package(package)
    if mode not in MODE_NAMES:
        raise ValueError(f"mode debe ser uno de {tuple(MODE_NAMES)}")
    config = overlay_config(fps, downscale)

    backup = out / "backup" / f"{package}.json"
    if not backup.exists():  # se guarda solo el estado original, la primera vez
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(
            json.dumps({"package": package, "original": get_overlay(adb, package)}), encoding="utf-8"
        )

    rc, output = adb.shell(f"device_config put game_overlay {package} {shlex.quote(config)}")
    if rc != 0:
        log(f"  No pude escribir la configuracion (codigo {rc}): {output.strip()[:200]}")
        return False
    rc, output = adb.shell(f"cmd game mode {mode} {package}")
    if rc != 0:
        log(f"  No pude cambiar el modo de juego (codigo {rc}): {output.strip()[:200]}")
        return False
    log(f"  Aplicado: {config} (modo {mode}). Si cambia la resolucion, reinicia el juego.")
    return True


def reset_config(adb, package: str, out: Path, log: Callable[[str], None] = print) -> bool:
    validate_package(package)
    backup = out / "backup" / f"{package}.json"
    original: Optional[str] = None
    if backup.exists():
        original = json.loads(backup.read_text(encoding="utf-8")).get("original")
    else:
        log("  No habia respaldo: se elimina la configuracion de game_overlay para este juego.")
    if original:
        rc, output = adb.shell(f"device_config put game_overlay {package} {shlex.quote(original)}")
    else:
        rc, output = adb.shell(f"device_config delete game_overlay {package}")
    ok = rc == 0
    adb.shell(f"cmd game mode standard {package}")
    if ok and backup.exists():
        backup.unlink()
    log("  Restaurado el estado original." if ok else f"  Fallo al restaurar: {output.strip()[:200]}")
    return ok


# --------------------------------------------------------------------------
# Veredicto de la prueba en vivo
# --------------------------------------------------------------------------

def live_verdict(avg_before: Optional[float], avg_after: Optional[float], cap: int) -> str:
    if avg_before is None or avg_after is None:
        return "SIN DATOS: faltan frames en alguna de las mediciones."
    if avg_before <= cap * 1.1:
        return (
            "INCONCLUSO: el juego ya corria cerca del tope. Proba con un tope mas bajo "
            "o una escena mas exigente."
        )
    if avg_after <= cap * 1.1:
        return f"APLICA EN VIVO: el FPS bajo de {avg_before:.1f} a {avg_after:.1f} sin reiniciar."
    return (
        f"NO APLICO EN VIVO: FPS {avg_before:.1f} -> {avg_after:.1f} (tope {cap}). "
        "Puede requerir reiniciar el juego, o el juego/fabricante ignora la intervencion."
    )


# --------------------------------------------------------------------------
# Reporte
# --------------------------------------------------------------------------

def _num(value: object) -> Optional[float]:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def load_rows(path: Path) -> List[Dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _sd(values: List[float]) -> Optional[float]:
    return statistics.stdev(values) if len(values) >= 2 else None


def aggregate(rows: List[Dict[str, str]]) -> Dict[Tuple[str, str], Dict[str, Optional[float]]]:
    groups: Dict[Tuple[str, str], List[Dict[str, str]]] = {}
    for row in rows:
        groups.setdefault((row["package"], row["label"]), []).append(row)
    result: Dict[Tuple[str, str], Dict[str, Optional[float]]] = {}
    for key, items in groups.items():
        def mean(name: str) -> Optional[float]:
            vals = [v for v in (_num(r.get(name)) for r in items) if v is not None]
            return sum(vals) / len(vals) if vals else None

        deltas = []
        for r in items:
            a, b = _num(r.get("temp_start_c")), _num(r.get("temp_end_c"))
            if a is not None and b is not None:
                deltas.append(b - a)
        result[key] = {
            "n": float(len(items)),
            "avg_fps": mean("avg_fps"),
            "sd_avg": _sd([v for v in (_num(r.get("avg_fps")) for r in items) if v is not None]),
            "p90_fps": mean("p90_fps"),
            "p99_fps": mean("p99_fps"),
            "stutter_pct_2x": mean("stutter_pct_2x"),
            "delta_temp": sum(deltas) / len(deltas) if deltas else None,
        }
    return result


def _pct(value: Optional[float], base: Optional[float]) -> str:
    if value is None or not base:
        return "-"
    return f"{100.0 * (value - base) / base:+.1f}%"


def pick_baseline(labels: List[str], requested: Optional[str] = None) -> Optional[str]:
    """Etiqueta que se usa como base: la pedida, 'baseline', o la primera que contenga 'base'."""
    if requested:
        return requested if requested in labels else None
    if "baseline" in labels:
        return "baseline"
    for label in labels:
        if "base" in label.lower():
            return label
    return None


def noise_verdict(s: Dict[str, Optional[float]], base: Dict[str, Optional[float]]) -> str:
    """Compara el promedio de FPS contra la variacion que hay entre repeticiones (indicativo)."""
    if s["avg_fps"] is None or base["avg_fps"] is None:
        return "sin datos"
    if (s["n"] or 0) < 2 or (base["n"] or 0) < 2:
        return "repetir"
    noise = max(s.get("sd_avg") or 0.0, base.get("sd_avg") or 0.0, 1.0)
    diff = s["avg_fps"] - base["avg_fps"]
    if abs(diff) <= 2 * noise:
        return "ruido"
    return "mejora" if diff > 0 else "empeora"


def format_report(rows: List[Dict[str, str]], base_label: Optional[str] = None) -> str:
    stats = aggregate(rows)
    packages = list(dict.fromkeys(r["package"] for r in rows))
    lines: List[str] = []
    for pkg in packages:
        labels = list(dict.fromkeys(r["label"] for r in rows if r["package"] == pkg))
        chosen = pick_baseline(labels, base_label)
        if chosen:
            labels.remove(chosen)
            labels.insert(0, chosen)
        base = stats.get((pkg, chosen)) if chosen else None
        lines.append(f"\n{pkg}" + (f"   (base: {chosen})" if chosen else "   (sin base: usa --base ETIQUETA)"))
        lines.append(
            f"{'config':<22}{'n':>3}{'prom':>8}{'sd':>6}{'P90':>8}{'P99':>8}{'tirones%':>10}"
            f"{'dTemp':>8}{'prom vs base':>14}{'P99 vs base':>13}  veredicto"
        )
        for label in labels:
            s = stats[(pkg, label)]
            is_base = label == chosen
            vs_avg = _pct(s["avg_fps"], base["avg_fps"]) if base and not is_base else "-"
            vs_p99 = _pct(s["p99_fps"], base["p99_fps"]) if base and not is_base else "-"
            verdict = noise_verdict(s, base) if base and not is_base else ("(base)" if is_base else "-")
            lines.append(
                f"{label:<22}{int(s['n'] or 0):>3}{fmt(s['avg_fps']):>8}{fmt(s['sd_avg']):>6}"
                f"{fmt(s['p90_fps']):>8}{fmt(s['p99_fps']):>8}{fmt(s['stutter_pct_2x']):>10}"
                f"{fmt(s['delta_temp']):>8}{vs_avg:>14}{vs_p99:>13}  {verdict}"
            )
    lines.append(
        "\nveredicto: 'ruido' = la diferencia es menor que la variacion entre repeticiones; "
        "'repetir' = faltan repeticiones (hace falta n>=2 en la config y en la base). Es indicativo."
        "\ntirones% = frames mas lentos que 2x la mediana (mide irregularidad, no FPS bajos)."
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Comandos
# --------------------------------------------------------------------------

def confirm(message: str, assume_yes: bool) -> None:
    if assume_yes:
        print(f"{message} [auto]")
        return
    try:
        input(f"{message} ")
    except EOFError:
        raise SystemExit("Hace falta una terminal interactiva (o usa --yes).")


def cmd_info(adb, args, out: Path) -> int:
    device = device_summary(adb)
    rates = refresh_rates(adb)
    print("Dispositivo:")
    print(f"  {device['manufacturer']} {device['model']} | Android {device['android']} "
          f"(API {device['sdk']}) | SoC {device['soc'] or device['hardware']}")
    print(f"  Tasas de refresco detectadas (aprox.): {rates or 'no detectadas'}")
    for w in compatibility_warnings(device):
        print(f"  AVISO: {w}")

    stamp = _stamp()
    folder = out / "info" / stamp
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "device.json").write_text(
        json.dumps({**device, "refresh_rates": rates}, indent=2), encoding="utf-8"
    )
    rc, text = adb.shell("cmd game help")
    (folder / "cmd_game_help.txt").write_text(text, encoding="utf-8")
    rc, text = adb.shell("dumpsys game")
    (folder / "dumpsys_game.txt").write_text(text, encoding="utf-8")
    game_manager = rc == 0 and "GameManagerService" in text
    print(f"  Game Manager (Game Mode): {'disponible' if game_manager else 'no detectado'}")
    if args.package:
        validate_package(args.package)
        print(f"  game_overlay actual para {args.package}: {get_overlay(adb, args.package) or 'sin configurar'}")
        rc, text = adb.shell(f"cmd game list-modes {args.package}")
        (folder / "list_modes.txt").write_text(text, encoding="utf-8")
        print(f"  Modos de juego: {text.strip() or 'sin datos'}")
    battery = read_battery(adb)
    print(f"  Bateria: {battery.get('level')}% | {battery.get('temp_c')} C | cargando: {battery.get('charging')}")
    print(f"  Detalles guardados en {folder}")
    return 0


def _await_game(adb, args) -> bool:
    """Espera a que el juego este en primer plano y deja `--settle` segundos para llegar a la escena."""
    print(f"Esperando que abras {args.package} (hasta {args.wait_game}s)...")
    if not wait_for_foreground(adb, args.package, args.wait_game):
        return False
    if args.settle:
        print(f"Juego detectado. Tenes {args.settle}s para llegar a la escena de prueba...")
        time.sleep(args.settle)
    return True


def cmd_measure(adb, args, out: Path) -> int:
    device = device_summary(adb)
    if args.wait_game:
        if not _await_game(adb, args):
            return 1
    else:
        confirm("Con el juego en una escena representativa, apreta Enter para medir.", args.yes)
    m = measure(adb, args.package, args.seconds, args.sample_every)
    record(m, args.label, args.config or "", out, device)
    return 0 if m.stats else 1


def cmd_apply(adb, args, out: Path) -> int:
    ok = apply_config(adb, args.package, args.fps, args.downscale, args.mode, out)
    return 0 if ok else 1


def cmd_reset(adb, args, out: Path) -> int:
    return 0 if reset_config(adb, args.package, out) else 1


def cmd_live_test(adb, args, out: Path) -> int:
    """Mide A (base), aplica el tope SIN reiniciar, mide B, restaura y mide C."""
    device = device_summary(adb)
    if args.wait_game:
        if not _await_game(adb, args):
            return 1
    else:
        confirm("Abri el juego en una escena que cargue bien el celu y apreta Enter.", args.yes)
    print("Medicion A: sin cambios")
    a = measure(adb, args.package, args.seconds, args.sample_every)
    record(a, "live-A-base", "", out, device)
    print(f"Aplicando tope de {args.fps} FPS sin reiniciar el juego...")
    if not apply_config(adb, args.package, args.fps, None, "performance", out):
        return 1
    time.sleep(3)
    print("Medicion B: con tope")
    b = measure(adb, args.package, args.seconds, args.sample_every)
    record(b, f"live-B-fps{args.fps}", f"fps={args.fps}", out, device)
    reset_config(adb, args.package, out)
    time.sleep(3)
    print("Medicion C: restaurado")
    c = measure(adb, args.package, args.seconds, args.sample_every)
    record(c, "live-C-reset", "", out, device)
    print("\nVeredicto (indicativo):")
    print("  " + live_verdict(
        a.stats.avg_fps if a.stats else None, b.stats.avg_fps if b.stats else None, args.fps
    ))
    return 0


def cmd_restart_test(adb, args, out: Path) -> int:
    """Compara configuraciones reiniciando el juego en cada una (necesario para la resolucion)."""
    device = device_summary(adb)
    specs = [parse_config_spec(s) for s in args.config]
    plan: List[Optional[Tuple[Optional[int], Optional[float]]]] = [None] + list(specs)
    order = plan * args.repeat  # intercalado: A B C A B C ... reduce el sesgo por calentamiento
    print(f"Plan: {len(order)} mediciones de {args.seconds}s (+{args.warmup}s de calentamiento cada una).")
    try:
        for idx, item in enumerate(order, 1):
            if item is None:
                label, cfg_text = "baseline", ""
                reset_config(adb, args.package, out)
            else:
                fps, ds = item
                label, cfg_text = config_label(fps, ds), ",".join(
                    p for p in (f"fps={fps}" if fps else "", f"downscale={ds:g}" if ds else "") if p
                )
                if not apply_config(adb, args.package, fps, ds, "performance", out):
                    print("  Se saltea esta configuracion.")
                    continue
            print(f"\n[{idx}/{len(order)}] {label}")
            if args.auto_restart:
                adb.shell(f"am force-stop {args.package}")
                adb.shell(f"monkey -p {args.package} -c android.intent.category.LAUNCHER 1")
                if not wait_for_foreground(adb, args.package, args.launch_wait):
                    print("  Se saltea esta medicion: el juego no abrio.")
                    continue
            else:
                confirm("Cerra el juego del todo, abrilo de nuevo, entra a la escena de prueba y apreta Enter.", args.yes)
            print(f"  Calentamiento {args.warmup}s...")
            time.sleep(args.warmup)
            m = measure(adb, args.package, args.seconds, args.sample_every)
            record(m, label, cfg_text, out, device)
            if args.cooldown and idx < len(order):
                print(f"  Enfriando {args.cooldown}s...")
                time.sleep(args.cooldown)
    finally:
        reset_config(adb, args.package, out)
    print("\nListo. Mira el resumen con: python3 ft_lab.py report")
    return 0


def cmd_report(adb, args, out: Path) -> int:
    path = Path(args.csv) if args.csv else out / "runs.csv"
    if not path.exists():
        print(f"No encontre {path}. Primero corre alguna medicion.")
        return 1
    print(format_report(load_rows(path), args.base))
    return 0


# --------------------------------------------------------------------------
# Sincronizacion de resultados a GitHub (rama aparte, sin tocar tu trabajo)
# --------------------------------------------------------------------------

def _git(args: List[str], cwd: Optional[Path] = None) -> Tuple[int, str]:
    proc = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def device_tag(out: Path) -> str:
    """Nombre de carpeta segun el modelo (de info/*/device.json); nunca usa el numero de serie."""
    files = sorted((out / "info").glob("*/device.json")) if (out / "info").exists() else []
    if files:
        try:
            d = json.loads(files[-1].read_text(encoding="utf-8"))
            tag = _safe(f"{d.get('manufacturer', '')}_{d.get('model', '')}".strip("_"))
            if tag:
                return tag
        except (ValueError, OSError):
            pass
    return "dispositivo"


def sync_results(out: Path, remote: str, branch: str = "lab-results", push: bool = True,
                 log: Callable[[str], None] = print) -> bool:
    """Copia `out` a data/<modelo>/ en la rama `branch` del remoto (clon temporal). Idempotente."""
    import shutil
    import tempfile

    if not out.exists():
        log(f"No hay carpeta {out}: nada que sincronizar.")
        return False
    tmp = Path(tempfile.mkdtemp(prefix="ft_sync_"))
    try:
        repo = tmp / "repo"
        rc, _ = _git(["clone", "--quiet", "--depth", "1", "--branch", branch, remote, str(repo)])
        if rc != 0:  # la rama todavia no existe: arrancar una nueva y vacia
            rc, msg = _git(["clone", "--quiet", "--depth", "1", remote, str(repo)])
            if rc != 0:
                # repo remoto vacio: clone devuelve 0 con aviso; si falla de verdad, informar
                log(f"No pude clonar {remote}: {msg}")
                return False
            _git(["checkout", "--quiet", "--orphan", branch], repo)
            _git(["rm", "-rfq", "."], repo)
        dest = repo / "data" / device_tag(out)
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copytree(out, dest, dirs_exist_ok=True)
        _git(["add", "-A"], repo)
        rc, status = _git(["status", "--porcelain"], repo)
        if not status:
            log("Sin cambios nuevos para sincronizar.")
            return True
        msg = f"Resultados {device_tag(out)} {_stamp()}"
        rc, text = _git(["-c", "user.name=ft-lab", "-c", "user.email=ft-lab@localhost",
                         "commit", "--quiet", "-m", msg], repo)
        if rc != 0:
            log(f"No pude hacer commit: {text}")
            return False
        if not push:
            log(f"Commit local hecho (sin push): {msg}")
            return True
        rc, text = _git(["push", "--quiet", "origin", f"HEAD:refs/heads/{branch}"], repo)
        if rc != 0:
            log(f"No pude subir a {remote} (rama {branch}): {text}")
            return False
        log(f"Resultados subidos a la rama {branch} en data/{device_tag(out)}/")
        return True
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def default_remote() -> Optional[str]:
    rc, url = _git(["remote", "get-url", "origin"], Path(__file__).resolve().parent)
    return url if rc == 0 and url else None


def cmd_sync(adb, args, out: Path) -> int:
    remote = args.remote or default_remote()
    if not remote:
        print("No encontre el remoto del repo. Usa --remote <url> (ej: https://github.com/HADEES001/frame-tuner).")
        return 1
    ok = sync_results(out, remote, args.branch, push=not args.no_push)
    return 0 if ok else 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _add_wait_options(sub_parser) -> None:
    sub_parser.add_argument("--wait-game", type=int, default=0, metavar="SEG",
                            help="esperar hasta SEG segundos a que abras el juego (en vez de usar sleep)")
    sub_parser.add_argument("--settle", type=int, default=0, metavar="SEG",
                            help="con --wait-game: segundos extra para llegar a la escena antes de medir")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ft_lab", description="FrameTuner Lab - Fase 0")
    p.add_argument("--serial", help="serie del dispositivo (adb -s)")
    p.add_argument("--adb", default="adb", help="ruta del binario adb")
    p.add_argument("--out", default="lab_out", help="carpeta de resultados")
    p.add_argument("--yes", action="store_true", help="no pedir confirmaciones")
    p.add_argument("--sync", action="store_true",
                   help="al terminar el comando, subir lab_out/ a la rama lab-results del repo")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("info", help="datos del celu y soporte de Game Mode")
    s.add_argument("package", nargs="?", help="paquete del juego (opcional)")
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("measure", help="medir FPS/P90/P99/temperatura del juego")
    s.add_argument("package")
    s.add_argument("--seconds", type=int, default=60)
    s.add_argument("--sample-every", type=int, default=10)
    s.add_argument("--label", default="manual")
    s.add_argument("--config", default="")
    _add_wait_options(s)
    s.set_defaults(func=cmd_measure)

    s = sub.add_parser("apply", help="aplicar tope de FPS y/o reduccion de resolucion")
    s.add_argument("package")
    s.add_argument("--fps", type=int)
    s.add_argument("--downscale", type=float)
    s.add_argument("--mode", default="performance", choices=list(MODE_NAMES))
    s.set_defaults(func=cmd_apply)

    s = sub.add_parser("reset", help="volver al estado original del juego")
    s.add_argument("package")
    s.set_defaults(func=cmd_reset)

    s = sub.add_parser("live-test", help="el tope de FPS aplica sin reiniciar el juego?")
    s.add_argument("package")
    s.add_argument("--fps", type=int, default=30)
    s.add_argument("--seconds", type=int, default=30)
    s.add_argument("--sample-every", type=int, default=10)
    _add_wait_options(s)
    s.set_defaults(func=cmd_live_test)

    s = sub.add_parser("restart-test", help="comparar configuraciones reiniciando el juego")
    s.add_argument("package")
    s.add_argument("--config", action="append", required=True,
                   help="ej: fps=30  |  downscale=0.7  |  fps=30,downscale=0.7 (repetible)")
    s.add_argument("--seconds", type=int, default=60)
    s.add_argument("--warmup", type=int, default=20)
    s.add_argument("--repeat", type=int, default=2)
    s.add_argument("--cooldown", type=int, default=0)
    s.add_argument("--sample-every", type=int, default=10)
    s.add_argument("--auto-restart", action="store_true",
                   help="reinicia con am/monkey (solo sirve si el juego arranca directo en partida)")
    s.add_argument("--launch-wait", type=int, default=25)
    s.set_defaults(func=cmd_restart_test)

    s = sub.add_parser("report", help="resumen comparativo de runs.csv")
    s.add_argument("--csv")
    s.add_argument("--base", help="etiqueta que se usa como base de comparacion")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("sync", help="subir lab_out/ a la rama lab-results del repo")
    s.add_argument("--remote", help="URL del repo (por defecto, el origin de este clon)")
    s.add_argument("--branch", default="lab-results")
    s.add_argument("--no-push", action="store_true", help="solo commit local (para probar)")
    s.set_defaults(func=cmd_sync)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    out = Path(args.out)
    adb = Adb(args.serial, args.adb)
    try:
        code = args.func(adb, args, out)
        if args.sync and args.command != "sync":
            remote = default_remote()
            if remote:
                sync_results(out, remote)
            else:
                print("--sync: no encontre el remoto del repo; usa el comando `sync --remote <url>`.")
        return code
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2
    except KeyboardInterrupt:
        print("\nInterrumpido. Si cambiaste la configuracion de un juego, usa: python3 ft_lab.py reset <paquete>")
        return 130


if __name__ == "__main__":
    sys.exit(main())
