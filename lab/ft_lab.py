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
import random
import re
import shlex
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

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
            if not adb_online(adb):
                log("  adb se desconecto: no es que el juego no aparezca.\n" + NO_DEVICE_HELP)
            else:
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


def append_row_fields(path: Path, fields: List[str], row: Dict[str, object]) -> None:
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not new:
        with path.open(newline="", encoding="utf-8") as fh:
            header = fh.readline().strip().split(",")
        if header != fields:  # el formato cambio: se conserva el archivo viejo aparte
            path.rename(path.with_name(f"{path.stem}.viejo-{_stamp()}{path.suffix}"))
            new = True
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in fields})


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
# Fase 1A: diagnostico de CPU, limpieza previa y sesiones largas
# --------------------------------------------------------------------------

CPU_HEADER_RE = re.compile(r"CPU usage from (\d+)ms to (\d+)ms ago")
CPU_PROC_RE = re.compile(r"^\s*[+-]?([\d.]+)%\s+(\d+)/(\S+?):\s+([\d.]+)%\s+user\s+\+\s+([\d.]+)%\s+kernel")
CPU_TOTAL_RE = re.compile(r"^\s*([\d.]+)%\s+TOTAL:")
MEASUREMENT_PROCS = ("com.termux", "adbd", "adb", "top", "python3", "sh")  # nuestra propia carga al medir desde el celu
DEFAULT_KEEP_PREFIXES = ("com.termux",)
# Nunca se cierran: force-stop cancela alarmas y recordatorios, y corta llamadas/mensajes.
PROTECTED_KEYWORDS = ("clock", "alarm", "calendar", "dialer", "phone", "telecom", "contact", "sms", "mms", "messaging")


def parse_cpuinfo(text: str) -> Dict[str, object]:
    """Lee `dumpsys cpuinfo`: ventana de tiempo, total y % de CPU por proceso."""
    window: Optional[Tuple[int, int]] = None
    total: Optional[float] = None
    procs: Dict[str, float] = {}
    for line in text.splitlines():
        m = CPU_HEADER_RE.search(line)
        if m:
            window = (int(m.group(1)), int(m.group(2)))
            continue
        m = CPU_TOTAL_RE.match(line)
        if m:
            total = float(m.group(1))
            continue
        m = CPU_PROC_RE.match(line)
        if m:
            name = m.group(3)
            procs[name] = procs.get(name, 0.0) + float(m.group(1))
    return {"window": window, "total": total, "procs": procs}


def window_is_recent(window: Optional[Tuple[int, int]], elapsed_s: float, slack_s: float = 15.0) -> bool:
    """La ventana de cpuinfo debe haber empezado despues de que arrancamos a diagnosticar."""
    if window is None:
        return False
    return window[0] <= (elapsed_s + slack_s) * 1000


def aggregate_cpu(samples: List[Dict[str, object]]) -> Dict[str, object]:
    seen = set()
    uniq: List[Dict[str, object]] = []
    for smp in samples:
        key = smp.get("window")
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        uniq.append(smp)
    n = len(uniq)
    names = set()
    for smp in uniq:
        names |= set(smp["procs"])  # type: ignore[arg-type]
    avg = {nm: sum(smp["procs"].get(nm, 0.0) for smp in uniq) / n for nm in names} if n else {}  # type: ignore[union-attr]
    peak = {nm: max(smp["procs"].get(nm, 0.0) for smp in uniq) for nm in names} if n else {}  # type: ignore[union-attr]
    totals = [smp["total"] for smp in uniq if smp.get("total") is not None]
    return {"n": n, "avg": avg, "peak": peak,
            "total_avg": (sum(totals) / len(totals)) if totals else None}  # type: ignore[arg-type]


def base_package(proc_name: str) -> str:
    return proc_name.split(":")[0]


def format_cpu_report(agg: Dict[str, object], package: str, third_party: Iterable[str], top: int = 10) -> str:
    third = set(third_party)
    avg: Dict[str, float] = agg["avg"]  # type: ignore[assignment]
    peak: Dict[str, float] = agg["peak"]  # type: ignore[assignment]
    total = agg["total_avg"]
    if not agg["n"]:
        return "Sin muestras validas de CPU."

    def share(pred: Callable[[str], bool]) -> float:
        return sum(v for k, v in avg.items() if pred(base_package(k)))

    game = share(lambda b: b == package)
    own = share(lambda b: b in MEASUREMENT_PROCS)
    apps = share(lambda b: b in third and b != package and b not in MEASUREMENT_PROCS)
    lines = [f"Muestras validas: {agg['n']}  |  % sobre el total de la CPU (todos los nucleos juntos)"]
    lines.append(f"  CPU total usada (prom): {fmt(total) if total is not None else '?'}%")
    lines.append(f"  El juego:                   {game:5.1f}%")
    lines.append(f"  Nuestra medicion (Termux/adb): {own:5.1f}%   <- ruido que agregamos al medir desde el celu")
    lines.append(f"  Otras apps instaladas:      {apps:5.1f}%   <- lo que la limpieza previa puede liberar")
    if total is not None:
        lines.append(f"  Sistema y resto:            {max(total - game - own - apps, 0.0):5.1f}%")
    lines.append(f"\nTop {top} procesos (sin el juego):")
    rows = sorted(((k, v) for k, v in avg.items() if base_package(k) != package), key=lambda kv: -kv[1])[:top]
    for name, v in rows:
        b = base_package(name)
        tag = "medicion" if b in MEASUREMENT_PROCS else ("app" if b in third else "sistema")
        lines.append(f"  {v:5.1f}% (pico {peak[name]:5.1f}%)  [{tag:<8}] {name}")
    return "\n".join(lines)


TOP_CPU_RE = re.compile(r"(\d+)%cpu\b.*?(\d+)%idle")
TOP_ROW_RE = re.compile(
    r"^\s*(\d+)\s+(\S+)\s+(\S+)\s+(-?\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+([A-Za-z])\s*([\d.]+)\s+([\d.]+)\s+(\S+)\s+(.+?)\s*$")


def parse_top(text: str) -> Dict[str, object]:
    """Lee `top -b`: usa la ULTIMA toma (la primera suele ser un acumulado). %CPU de cada fila: 100 = un nucleo entero."""
    parts = text.split("Tasks:")
    block = parts[-1] if len(parts) > 1 else text
    cores = 1
    idle: Optional[float] = None
    m = TOP_CPU_RE.search(block)
    if m:
        cores = max(int(m.group(1)) // 100, 1)
        idle = float(m.group(2))
    rows: List[Tuple[int, float, str]] = []
    for line in block.splitlines():
        r = TOP_ROW_RE.match(line)
        if r:
            args = r.group(12).split()
            name = args[0] if args else r.group(12)
            if name.startswith("[") and not name.endswith("]") and len(args) > 1:
                name = " ".join(args)
            rows.append((int(r.group(1)), float(r.group(9)), name))
    busy = ((cores * 100 - idle) / cores) if idle is not None else None
    return {"cores": cores, "idle": idle, "busy": busy, "rows": rows}


def top_to_sample(parsed: Dict[str, object]) -> Dict[str, object]:
    """Convierte una toma de top al formato de aggregate_cpu: % sobre el total de la CPU (todos los nucleos)."""
    cores = parsed["cores"]
    procs: Dict[str, float] = {}
    for _pid, cpu, name in parsed["rows"]:  # type: ignore[union-attr]
        procs[name] = procs.get(name, 0.0) + cpu / cores  # type: ignore[operator]
    return {"window": None, "total": parsed["busy"], "procs": procs}


THREAD_MAX_PCT = 105.0  # un hilo no puede pasar de un nucleo (100%); mas es un artefacto de medicion


def aggregate_threads(snapshots: List[Dict[str, object]]) -> List[Tuple[str, float, float]]:
    """Por hilo: (nombre, % promedio de un nucleo, pico) entre las tomas; el mas ocupado primero.
    Se descartan las lecturas imposibles (> 105%): pasa con hilos que nacen y mueren durante la toma."""
    sums: Dict[str, float] = {}
    counts: Dict[str, int] = {}
    peaks: Dict[str, float] = {}
    for snap in snapshots:
        for tid, cpu, name in snap["rows"]:  # type: ignore[union-attr]
            if cpu > THREAD_MAX_PCT:
                continue
            key = f"{name}#{tid}"
            sums[key] = sums.get(key, 0.0) + cpu
            counts[key] = counts.get(key, 0) + 1
            peaks[key] = max(peaks.get(key, 0.0), cpu)
    out = [(k, sums[k] / counts[k], peaks[k]) for k in sums]
    return sorted(out, key=lambda t: -t[1])


def count_invalid_thread_readings(snapshots: List[Dict[str, object]]) -> int:
    return sum(1 for snap in snapshots for _t, cpu, _n in snap["rows"] if cpu > THREAD_MAX_PCT)  # type: ignore[union-attr]


def format_thread_report(threads: List[Tuple[str, float, float]], top: int = 6) -> str:
    if not threads:
        return "Hilos del juego: no se pudieron leer (mira top_hilos_*.txt)."
    lines = ["Hilos del juego mas ocupados (100% = un nucleo entero):"]
    for key, avg, peak in threads[:top]:
        lines.append(f"  {avg:5.1f}% (pico {peak:5.1f}%)  {key}")
    hot = threads[0][1]
    if hot >= 85:
        lines.append("  -> Un hilo esta casi al tope de un nucleo: compatible con limite de CPU de un solo hilo "
                     "(hipotesis; falta confirmar con el cambio de frecuencias).")
    elif hot >= 60:
        lines.append("  -> Hay un hilo bastante cargado (60-85%): vigilar, no es concluyente.")
    else:
        lines.append("  -> Ningun hilo cerca del tope de un nucleo: no parece un limite de CPU de un solo hilo.")
    return "\n".join(lines)


def parse_pressure(text: str) -> Dict[str, float]:
    """`/proc/pressure/memory`: devuelve some_avg10, some_avg60, full_avg10, full_avg60 (en %)."""
    res: Dict[str, float] = {}
    for line in text.splitlines():
        m = re.match(r"(some|full)\s+avg10=([\d.]+)\s+avg60=([\d.]+)", line.strip())
        if m:
            res[f"{m.group(1)}_avg10"] = float(m.group(2))
            res[f"{m.group(1)}_avg60"] = float(m.group(3))
    return res


def read_mem_state(adb) -> Dict[str, float]:
    """Estado de memoria para el diagnostico: swap, presion (PSI) y contadores de paginas."""
    state: Dict[str, float] = {}
    rc, out = adb.shell("cat /proc/meminfo")
    if rc == 0:
        for key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            m = re.search(rf"{key}:\s+(\d+)\s*kB", out)
            if m:
                state[key] = int(m.group(1)) / 1024.0
    rc, out = adb.shell("cat /proc/pressure/memory")
    if rc == 0:
        state.update(parse_pressure(out))
    rc, out = adb.shell("cat /proc/vmstat")
    if rc == 0:
        for key in ("pswpin", "pswpout", "pgmajfault"):
            m = re.search(rf"^{key}\s+(\d+)", out, re.M)
            if m:
                state[key] = float(m.group(1))
    return state


def format_mem_report(before: Dict[str, float], after: Dict[str, float], seconds: float) -> str:
    if not after:
        return "Memoria: sin datos."
    lines = ["Memoria:"]
    if "MemAvailable" in after:
        lines.append(f"  RAM disponible: {before.get('MemAvailable', float('nan')):.0f} MB al inicio -> "
                     f"{after['MemAvailable']:.0f} MB al final (de {after.get('MemTotal', 0):.0f} MB)")
    if "SwapTotal" in after and "SwapFree" in after:
        used = after["SwapTotal"] - after["SwapFree"]
        lines.append(f"  Swap usado: {used:.0f} MB de {after['SwapTotal']:.0f} MB")
    if "some_avg60" in after:
        lines.append(f"  Presion de memoria (PSI): algunos procesos esperando {after['some_avg10']:.1f}% (10s) / "
                     f"{after['some_avg60']:.1f}% (60s); todos esperando {after.get('full_avg10', 0):.1f}% / {after.get('full_avg60', 0):.1f}%")
        if max(after["some_avg10"], after["some_avg60"]) >= 5:
            lines.append("  -> Hay presion de memoria sostenida (criterio propio: >= 5%). Cerrar apps de fondo podria ayudar.")
        else:
            lines.append("  -> Presion de memoria baja (criterio propio: < 5%).")
    else:
        lines.append("  Presion de memoria (PSI): este celu no la deja leer desde adb.")
    if seconds > 0 and all(k in before and k in after for k in ("pswpin", "pswpout", "pgmajfault")):
        lines.append(f"  Paginas por segundo durante la medicion: swap in {(after['pswpin'] - before['pswpin']) / seconds:.0f}, "
                     f"swap out {(after['pswpout'] - before['pswpout']) / seconds:.0f}, "
                     f"fallos mayores {(after['pgmajfault'] - before['pgmajfault']) / seconds:.0f}")
    return "\n".join(lines)


def read_meminfo(adb) -> Dict[str, int]:
    rc, out = adb.shell("cat /proc/meminfo")
    res: Dict[str, int] = {}
    if rc != 0:
        return res
    for key in ("MemTotal", "MemAvailable"):
        m = re.search(rf"{key}:\s+(\d+)\s*kB", out)
        if m:
            res[key] = int(m.group(1)) // 1024
    return res


def list_third_party(adb) -> List[str]:
    rc, out = adb.shell("pm list packages -3")
    names = [l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith("package:")] if rc == 0 else []
    return [n for n in names if PKG_RE.match(n)]


def clean_targets(adb, package: str, keep: Iterable[str] = ()) -> List[str]:
    """Apps instaladas que se pueden cerrar: todas menos el juego, Termux, el teclado, alarmas/calendario/telefono y las que pidas conservar."""
    validate_package(package)
    keep_set = {package, *keep}
    rc, ime = adb.shell("settings get secure default_input_method")
    if rc == 0 and "/" in ime:
        keep_set.add(ime.strip().split("/")[0])
    return sorted(
        p for p in list_third_party(adb)
        if p not in keep_set and not p.startswith(DEFAULT_KEEP_PREFIXES)
        and not any(k in p.lower() for k in PROTECTED_KEYWORDS)
    )


def clean_background(adb, package: str, keep: Iterable[str] = (), log: Callable[[str], None] = print) -> List[str]:
    """Cierra (force-stop) las apps de fondo. No toca archivos ni datos; las apps se reabren al usarlas."""
    targets = clean_targets(adb, package, keep)
    for pkg in targets:
        adb.shell(f"am force-stop {pkg}")
    adb.shell("am kill-all")
    log(f"  Limpieza previa: {len(targets)} apps cerradas.")
    return targets


def parse_run_spec(spec: str) -> Tuple[Optional[int], Optional[float], bool]:
    """'fps=30,downscale=0.7,clean' -> (30, 0.7, True). 'clean' solo -> (None, None, True)."""
    tokens = [t.strip() for t in spec.split(",") if t.strip()]
    clean = "clean" in tokens
    rest = ",".join(t for t in tokens if t != "clean")
    fps, ds = parse_config_spec(rest) if rest else (None, None)
    if fps is None and ds is None and not clean:
        raise ValueError("Config vacia.")
    return fps, ds, clean


def run_label(fps: Optional[int], ds: Optional[float], clean: bool) -> str:
    parts = [config_label(fps, ds)] if (fps is not None or ds is not None) else []
    if clean:
        parts.append("clean")
    return "+".join(parts) or "baseline"


TEMP_TYPES = {0: "cpu", 1: "gpu", 2: "battery", 3: "skin"}


def parse_thermal_temps(text: str) -> Dict[str, float]:
    """Temperaturas del servicio termico (CPU/GPU/bateria/piel) si el equipo las informa."""
    res: Dict[str, float] = {}
    for m in re.finditer(r"mValue=(-?[\d.]+),\s*mType=(\d+)", text):
        kind = TEMP_TYPES.get(int(m.group(2)))
        value = float(m.group(1))
        if kind and value > -50:
            res[kind] = max(res.get(kind, value), value)
    return res


def read_thermal_temps(adb) -> Dict[str, float]:
    rc, out = adb.shell("dumpsys thermalservice")
    return parse_thermal_temps(out) if rc == 0 else {}


SESSION_FIELDS = [
    "timestamp", "window", "minute", "avg_fps", "p50_fps", "p90_fps", "p99_fps", "stutter_pct_2x",
    "total_frames", "temp_batt_c", "temp_cpu_c", "temp_gpu_c", "temp_skin_c", "thermal_status", "battery_level",
    "cpu_big_pct", "cpu_little_pct", "cpu_big_mhz", "mem_avail_mb", "swap_used_mb", "psi_some_avg10",
    "swap_out_pps", "major_faults_ps",
]
# Variables cuyo cambio entre el inicio y el final de la sesion se compara con la caida de FPS.
TREND_KEYS = ["cpu_big_pct", "cpu_little_pct", "temp_cpu_c", "temp_skin_c", "mem_avail_mb",
              "swap_used_mb", "psi_some_avg10", "swap_out_pps"]
SESSION_SUMMARY_FIELDS = [
    "timestamp", "label", "clean", "minutes", "windows", "fps_start", "fps_end", "fps_change_pct",
    "avg_fps", "p99_fps", "stutter_pct_2x", "temp_rise_c", "battery_drop_pct", "device",
] + [f"{k}_{edge}" for k in TREND_KEYS for edge in ("start", "end")]


CPU_FREQ_CMD = ('for c in /sys/devices/system/cpu/cpu[0-9]*; do '
                'echo "${c##*/} $(cat $c/cpufreq/scaling_cur_freq 2>/dev/null) '
                '$(cat $c/cpufreq/cpuinfo_max_freq 2>/dev/null)"; done')


def parse_cpu_freqs(text: str) -> Dict[str, float]:
    """Frecuencia actual de cada nucleo como % de su maximo, separando los nucleos grandes (maximo mas alto) de los chicos."""
    cores: List[Tuple[float, float]] = []
    for line in text.splitlines():
        m = re.match(r"^cpu\d+\s+(\d+)\s+(\d+)\s*$", line.strip())
        if m and int(m.group(2)) > 0:
            cores.append((float(m.group(1)), float(m.group(2))))
    if not cores:
        return {}
    top_max = max(mx for _c, mx in cores)
    bottom_max = min(mx for _c, mx in cores)
    big = [(c, mx) for c, mx in cores if mx == top_max] if top_max != bottom_max else []
    little = [(c, mx) for c, mx in cores if mx != top_max] if big else cores
    res: Dict[str, float] = {"little_pct": 100.0 * sum(c / mx for c, mx in little) / len(little)}
    if big:
        res["big_pct"] = 100.0 * sum(c / mx for c, mx in big) / len(big)
        res["big_mhz"] = sum(c for c, _mx in big) / len(big) / 1000.0
    return res


def read_cpu_freqs(adb, samples: int = 5, gap_s: float = 0.4,
                   sleep: Callable[[float], None] = time.sleep) -> Dict[str, float]:
    """Promedio de varias lecturas instantaneas (la frecuencia cambia con la carga, una sola foto engana)."""
    reads: List[Dict[str, float]] = []
    for i in range(samples):
        rc, out = adb.shell(CPU_FREQ_CMD)
        if rc == 0:
            parsed = parse_cpu_freqs(out)
            if parsed:
                reads.append(parsed)
        if i < samples - 1:
            sleep(gap_s)
    keys = {k for r in reads for k in r}
    return {k: sum(r[k] for r in reads if k in r) / sum(1 for r in reads if k in r) for k in keys}


def explain_drop(summary: Dict[str, object]) -> List[str]:
    """Cruza la caida de FPS con lo que cambio en el sistema. Umbrales propios, declarados en cada linea."""
    def edge(key: str, which: str) -> Optional[float]:
        v = summary.get(f"{key}_{which}")
        return None if v in (None, "") else float(v)  # type: ignore[arg-type]

    out: List[str] = []
    drop = summary.get("fps_change_pct")
    if drop in (None, "") or float(drop) > -10:  # type: ignore[arg-type]
        return out
    clues = 0
    for key, name in (("cpu_big_pct", "nucleos grandes"), ("cpu_little_pct", "nucleos chicos")):
        a, b = edge(key, "start"), edge(key, "end")
        if a and b is not None and b <= a * 0.85:
            out.append(f"- Frecuencia de los {name}: {a:.0f}% -> {b:.0f}% de su maximo (bajo 15% o mas). "
                       "Compatible con limitacion por calor o por politica del fabricante.")
            clues += 1
    a, b = edge("temp_cpu_c", "start"), edge("temp_cpu_c", "end")
    if a is not None and b is not None and b - a >= 8:
        out.append(f"- Temperatura de CPU: {a:.0f} -> {b:.0f} C (subio 8 C o mas).")
        clues += 1
    a, b = edge("swap_used_mb", "start"), edge("swap_used_mb", "end")
    p0, p1 = edge("psi_some_avg10", "start"), edge("psi_some_avg10", "end")
    if (a is not None and b is not None and b - a >= 300) or (p1 is not None and p1 >= 5 and (p0 is None or p1 > p0)):
        out.append(f"- Memoria: swap {a if a is not None else '?'} -> {b if b is not None else '?'} MB, "
                   f"presion {p0 if p0 is not None else '?'} -> {p1 if p1 is not None else '?'}% "
                   "(swap +300 MB o presion >= 5% y creciente). Compatible con presion de memoria creciente.")
        clues += 1
    if clues == 0:
        out.append("- Ni las frecuencias bajaron, ni subio la temperatura, ni crecio la presion de memoria: "
                   "la caida no se explica con estas variables (apunta al propio juego; hipotesis).")
    out.append("(Criterios propios, no estandar. Las frecuencias son promedios de lecturas instantaneas, no un registro continuo.)")
    return out


def _mean(values: List[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def summarize_session(rows: List[Dict[str, object]], window_s: int = 60, edge_minutes: int = 5) -> Optional[Dict[str, object]]:
    """Compara el inicio y el final de la sesion para detectar caidas de rendimiento."""
    valid = [r for r in rows if r.get("avg_fps") is not None]
    if len(valid) < 4:
        return None
    k = max(1, min(len(valid) // 3, int(edge_minutes * 60 / window_s)))
    first, last = valid[:k], valid[-k:]
    fps_start = _mean([float(r["avg_fps"]) for r in first])  # type: ignore[arg-type]
    fps_end = _mean([float(r["avg_fps"]) for r in last])  # type: ignore[arg-type]
    change = 100.0 * (fps_end - fps_start) / fps_start if fps_start else None  # type: ignore[operator]

    def pick(r: Dict[str, object]) -> Optional[float]:
        for key in ("temp_cpu_c", "temp_skin_c", "temp_batt_c"):
            if r.get(key) is not None:
                return float(r[key])  # type: ignore[arg-type]
        return None

    t0, t1 = pick(valid[0]), pick(valid[-1])
    b0, b1 = valid[0].get("battery_level"), valid[-1].get("battery_level")
    trends: Dict[str, Optional[float]] = {}
    for key in TREND_KEYS:
        trends[f"{key}_start"] = _mean([float(r[key]) for r in first if r.get(key) is not None])  # type: ignore[arg-type]
        trends[f"{key}_end"] = _mean([float(r[key]) for r in last if r.get(key) is not None])  # type: ignore[arg-type]
    return {
        **trends,
        "windows": len(valid),
        "fps_start": fps_start,
        "fps_end": fps_end,
        "fps_change_pct": change,
        "avg_fps": _mean([float(r["avg_fps"]) for r in valid]),  # type: ignore[arg-type]
        "p99_fps": _mean([float(r["p99_fps"]) for r in valid if r.get("p99_fps") is not None]),  # type: ignore[arg-type]
        "stutter_pct_2x": _mean([float(r["stutter_pct_2x"]) for r in valid if r.get("stutter_pct_2x") is not None]),  # type: ignore[arg-type]
        "temp_rise_c": (t1 - t0) if (t0 is not None and t1 is not None) else None,
        "battery_drop_pct": (b0 - b1) if (b0 is not None and b1 is not None) else None,  # type: ignore[operator]
    }


def session_verdict(summary: Optional[Dict[str, object]]) -> str:
    if not summary or summary.get("fps_change_pct") is None:
        return "Sesion demasiado corta para sacar conclusiones (hacen falta al menos 4 ventanas con datos)."
    change = float(summary["fps_change_pct"])  # type: ignore[arg-type]
    if change <= -10:
        return f"El rendimiento CAE {abs(change):.1f}% entre el inicio y el final: posible estrangulamiento termico."
    if change <= -3:
        return f"Caida leve de {abs(change):.1f}% entre el inicio y el final."
    return "Rendimiento estable durante toda la sesion."


def run_session(
    adb,
    package: str,
    minutes: float,
    window_s: int,
    out: Path,
    label: str,
    device: Dict[str, str],
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> List[Dict[str, object]]:
    """Mide ventanas consecutivas durante `minutes` y guarda una fila por ventana."""
    validate_package(package)
    total_windows = max(1, int(round(minutes * 60 / window_s)))
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"session_{_safe(label)}_{_stamp()}.csv"
    rows: List[Dict[str, object]] = []
    empty = 0
    prev_mem: Dict[str, float] = read_mem_state(adb)
    prev_t = time.time()
    try:
        for i in range(1, total_windows + 1):
            m = measure(adb, package, window_s, sample_every=window_s, sleep=sleep, log=log)
            temps = read_thermal_temps(adb)
            freqs = read_cpu_freqs(adb, sleep=sleep)
            mem = read_mem_state(adb)
            now_t = time.time()
            dt_s = max(now_t - prev_t, 1.0)
            swap_out = ((mem["pswpout"] - prev_mem["pswpout"]) / dt_s) if "pswpout" in mem and "pswpout" in prev_mem else None
            majfl = ((mem["pgmajfault"] - prev_mem["pgmajfault"]) / dt_s) if "pgmajfault" in mem and "pgmajfault" in prev_mem else None
            prev_mem, prev_t = mem, now_t
            s = m.stats
            if s is None:
                empty += 1
                log(f"  [{i}/{total_windows}] sin datos del juego (esta en primer plano?)")
                if empty >= 3:
                    log("  3 ventanas seguidas sin datos: se corta la sesion.")
                    break
                continue
            empty = 0
            row: Dict[str, object] = {
                "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
                "window": i,
                "minute": round(i * window_s / 60, 1),
                "avg_fps": None if s.avg_fps is None else round(s.avg_fps, 2),
                "p50_fps": None if s.p50_fps is None else round(s.p50_fps, 2),
                "p90_fps": None if s.p90_fps is None else round(s.p90_fps, 2),
                "p99_fps": None if s.p99_fps is None else round(s.p99_fps, 2),
                "stutter_pct_2x": None if s.stutter_pct_2x is None else round(s.stutter_pct_2x, 2),
                "total_frames": s.total_frames,
                "temp_batt_c": m.temp_end,
                "temp_cpu_c": temps.get("cpu"),
                "temp_gpu_c": temps.get("gpu"),
                "temp_skin_c": temps.get("skin"),
                "thermal_status": m.thermal_status_end,
                "battery_level": read_battery(adb).get("level"),
                "cpu_big_pct": None if "big_pct" not in freqs else round(freqs["big_pct"], 1),
                "cpu_little_pct": None if "little_pct" not in freqs else round(freqs["little_pct"], 1),
                "cpu_big_mhz": None if "big_mhz" not in freqs else round(freqs["big_mhz"]),
                "mem_avail_mb": None if "MemAvailable" not in mem else round(mem["MemAvailable"]),
                "swap_used_mb": None if "SwapTotal" not in mem or "SwapFree" not in mem else round(mem["SwapTotal"] - mem["SwapFree"]),
                "psi_some_avg10": mem.get("some_avg10"),
                "swap_out_pps": None if swap_out is None else round(swap_out),
                "major_faults_ps": None if majfl is None else round(majfl),
            }
            rows.append(row)
            append_row_fields(path, SESSION_FIELDS, row)
            log(f"  [{i}/{total_windows}] min {row['minute']}: {fmt(s.avg_fps)} FPS | P99 {fmt(s.p99_fps)} | "
                f"tirones {fmt(s.stutter_pct_2x)}% | bateria {fmt(m.temp_end)} C"
                + (f" | CPU {fmt(temps.get('cpu'))} C" if "cpu" in temps else "")
                + (f" | nucleos grandes {freqs['big_pct']:.0f}%" if "big_pct" in freqs else "")
                + (f" | RAM libre {row['mem_avail_mb']} MB" if row["mem_avail_mb"] is not None else "")
                + (f" | swap {row['swap_used_mb']} MB" if row["swap_used_mb"] is not None else ""))
    except KeyboardInterrupt:
        log("\n  Sesion interrumpida: se resume lo medido hasta ahora.")
    log(f"  Datos de la sesion en {path}")
    return rows


# --------------------------------------------------------------------------
# ab-live: alternar una palanca ON/OFF dentro de la MISMA sesion (sin reiniciar el juego)
# --------------------------------------------------------------------------

# Palancas que NO exigen reiniciar el juego. Cada una: (comando ON, comando OFF). El OFF es siempre el estado de reposo.
LEVERS: Dict[str, Tuple[str, str]] = {
    "fixed-perf": ("cmd power set-fixed-performance-mode-enabled true",
                   "cmd power set-fixed-performance-mode-enabled false"),
}

ABLIVE_FIELDS = [
    "timestamp", "pair", "state", "window", "avg_fps", "p99_fps", "stutter_pct_2x", "total_frames",
    "temp_cpu_c", "temp_skin_c", "cpu_big_pct", "cpu_little_pct", "mem_avail_mb", "swap_used_mb", "psi_some_avg10",
]
ABLIVE_SUMMARY_FIELDS = [
    "timestamp", "label", "lever", "pairs", "mean_rel_pct", "ci_low_pct", "ci_high_pct", "wins", "margin_pct",
    "verdict", "device",
]


def bootstrap_ci(values: List[float], reps: int = 10000, alpha: float = 0.05, seed: int = 12345) -> Tuple[float, float, float]:
    """Media y su intervalo de confianza por bootstrap percentil (semilla fija: mismo resultado cada vez)."""
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(reps))
    lo = means[int((alpha / 2) * reps)]
    hi = means[min(int((1 - alpha / 2) * reps), reps - 1)]
    return sum(values) / n, lo, hi


def paired_verdict(pairs: List[Tuple[float, float]], margin_pct: float = 5.0, min_pairs: int = 4) -> Dict[str, object]:
    """pairs = [(fps_on, fps_off)]. Diferencia relativa por par ((on-off)/off), IC 95 % y veredicto con margen minimo."""
    valid = [(on, off) for on, off in pairs if off and off > 0]
    if len(valid) < min_pairs:
        return {"pairs": len(valid), "verdict": f"repetir: hacen falta al menos {min_pairs} pares validos (hay {len(valid)})",
                "mean_rel_pct": None, "ci_low_pct": None, "ci_high_pct": None, "wins": None, "margin_pct": margin_pct}
    rel = [100.0 * (on - off) / off for on, off in valid]
    mean, lo, hi = bootstrap_ci(rel)
    wins = sum(1 for on, off in valid if on > off)
    if lo >= margin_pct:
        verdict = f"MEJORA: el intervalo ({lo:+.1f}% a {hi:+.1f}%) queda por encima del margen de {margin_pct:g}%"
    elif lo > 0:
        verdict = f"mejora pequena: el intervalo ({lo:+.1f}% a {hi:+.1f}%) excluye 0 pero no alcanza el margen de {margin_pct:g}%"
    elif hi < 0:
        verdict = f"EMPEORA: el intervalo ({lo:+.1f}% a {hi:+.1f}%) queda por debajo de 0"
    elif lo >= -margin_pct and hi <= margin_pct:
        verdict = f"sin efecto distinguible: el intervalo ({lo:+.1f}% a {hi:+.1f}%) cae dentro de +-{margin_pct:g}%"
    else:
        verdict = f"no concluyente: el intervalo ({lo:+.1f}% a {hi:+.1f}%) es demasiado ancho; hacen falta mas pares"
    return {"pairs": len(valid), "mean_rel_pct": mean, "ci_low_pct": lo, "ci_high_pct": hi, "wins": wins,
            "margin_pct": margin_pct, "verdict": verdict}


def window_system_state(adb, sleep: Callable[[float], None] = time.sleep) -> Dict[str, object]:
    """Foto del sistema para una ventana: temperaturas, frecuencias y memoria."""
    temps = read_thermal_temps(adb)
    freqs = read_cpu_freqs(adb, sleep=sleep)
    mem = read_mem_state(adb)
    return {
        "temp_cpu_c": temps.get("cpu"),
        "temp_skin_c": temps.get("skin"),
        "cpu_big_pct": None if "big_pct" not in freqs else round(freqs["big_pct"], 1),
        "cpu_little_pct": None if "little_pct" not in freqs else round(freqs["little_pct"], 1),
        "mem_avail_mb": None if "MemAvailable" not in mem else round(mem["MemAvailable"]),
        "swap_used_mb": None if "SwapTotal" not in mem or "SwapFree" not in mem else round(mem["SwapTotal"] - mem["SwapFree"]),
        "psi_some_avg10": mem.get("some_avg10"),
    }


def _lever_cmd_ok(rc: int, out: str) -> bool:
    return rc == 0 and not re.search(r"exception|unknown command|error|not found", out, re.I)


def run_ab_live(
    adb,
    package: str,
    lever: str,
    pairs: int,
    window_s: int,
    out: Path,
    label: str,
    margin_pct: float = 5.0,
    toggle_wait_s: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> Dict[str, object]:
    """Alterna la palanca ON/OFF ventana por ventana. El orden se invierte en cada par (OFF-ON, ON-OFF, ...) para que la deriva lenta
    del juego se reparta por igual. Siempre deja la palanca en OFF al terminar."""
    validate_package(package)
    if lever not in LEVERS:
        raise ValueError(f"Palanca desconocida: {lever!r}. Disponibles: {', '.join(sorted(LEVERS))}")
    cmd_on, cmd_off = LEVERS[lever]
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"ablive_{_safe(label)}_{_stamp()}.csv"
    results: List[Tuple[float, float]] = []
    empty = 0
    wcount = 0
    aborted = ""

    def switch(state: str) -> bool:
        rc, text = adb.shell(cmd_on if state == "ON" else cmd_off)
        if not _lever_cmd_ok(rc, text):
            log(f"  La palanca no respondio bien al comando {state}: {text.strip()[:120] or '(sin salida)'}")
            return False
        sleep(toggle_wait_s)
        return True

    try:
        if not switch("OFF"):
            aborted = "no se pudo poner la palanca en OFF al empezar"
            raise RuntimeError(aborted)
        for i in range(1, pairs + 1):
            order = ["OFF", "ON"] if i % 2 == 1 else ["ON", "OFF"]
            got: Dict[str, float] = {}
            for state in order:
                if not switch(state):
                    aborted = f"fallo al cambiar a {state}"
                    raise RuntimeError(aborted)
                m = measure(adb, package, window_s, sample_every=window_s, sleep=sleep, log=lambda _m: None)
                st = window_system_state(adb, sleep=sleep)
                s = m.stats
                if s is None or s.avg_fps is None:
                    empty += 1
                    log(f"  [par {i}] {state}: sin datos del juego (esta en primer plano?)")
                    if empty >= 3:
                        aborted = "3 ventanas seguidas sin datos"
                        raise RuntimeError(aborted)
                    continue
                empty = 0
                wcount += 1
                got[state] = s.avg_fps
                row = {"timestamp": dt.datetime.now().isoformat(timespec="seconds"), "pair": i, "state": state,
                       "window": wcount, "avg_fps": round(s.avg_fps, 2),
                       "p99_fps": None if s.p99_fps is None else round(s.p99_fps, 2),
                       "stutter_pct_2x": None if s.stutter_pct_2x is None else round(s.stutter_pct_2x, 2),
                       "total_frames": s.total_frames, **st}
                append_row_fields(path, ABLIVE_FIELDS, row)
                log(f"  [par {i}/{pairs}] {state:<3}: {fmt(s.avg_fps)} FPS | P99 {fmt(s.p99_fps)} | tirones {fmt(s.stutter_pct_2x)}%"
                    + (f" | CPU {fmt(st['temp_cpu_c'])} C" if st.get("temp_cpu_c") is not None else "")
                    + (f" | nucleos grandes {st['cpu_big_pct']:.0f}%" if st.get("cpu_big_pct") is not None else ""))
            if "ON" in got and "OFF" in got:
                results.append((got["ON"], got["OFF"]))
    except KeyboardInterrupt:
        aborted = "interrumpido por el usuario"
        log("\n  Interrumpido: se resume lo medido hasta ahora.")
    except RuntimeError:
        pass
    finally:
        rc, text = adb.shell(cmd_off)
        if _lever_cmd_ok(rc, text):
            log("  Palanca restaurada a OFF.")
        else:
            log(f"  ATENCION: no pude confirmar que la palanca quedo en OFF. Apagala a mano con: adb shell {cmd_off}")
    verdict = paired_verdict(results, margin_pct)
    verdict["aborted"] = aborted
    log(f"  Datos en {path}")
    return verdict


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
    specs = [parse_run_spec(s) for s in args.config]
    plan: List[Optional[Tuple[Optional[int], Optional[float], bool]]] = [None] + list(specs)
    order = plan * args.repeat  # intercalado: A B C A B C ... reduce el sesgo por calentamiento
    print(f"Plan: {len(order)} mediciones de {args.seconds}s (+{args.warmup}s de calentamiento cada una).")
    try:
        for idx, item in enumerate(order, 1):
            if item is None:
                label, cfg_text = "baseline", ""
                reset_config(adb, args.package, out)
            else:
                fps, ds, clean = item
                label = run_label(fps, ds, clean)
                cfg_text = ",".join(
                    p for p in (f"fps={fps}" if fps else "", f"downscale={ds:g}" if ds else "", "clean" if clean else "") if p
                )
                if fps is None and ds is None:
                    reset_config(adb, args.package, out)
                elif not apply_config(adb, args.package, fps, ds, "performance", out):
                    print("  Se saltea esta configuracion.")
                    continue
                if clean:
                    clean_background(adb, args.package, args.keep or [])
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


def cmd_diagnose(adb, args, out: Path) -> int:
    """Mientras jugas, mide quien consume CPU (con `top`, en vivo), el hilo mas cargado del juego y la memoria."""
    validate_package(args.package)
    if args.wait_game:
        if not _await_game(adb, args):
            return 1
    else:
        confirm("Con el juego en una escena representativa, apreta Enter para diagnosticar.", args.yes)
    third = set(list_third_party(adb))
    folder = out / "diag" / _stamp()
    folder.mkdir(parents=True, exist_ok=True)
    rc, pid_out = adb.shell(f"pidof {args.package}")
    pid = pid_out.split()[0] if rc == 0 and pid_out.split() and pid_out.split()[0].isdigit() else None
    mem0 = read_mem_state(adb)
    started = time.time()
    samples: List[Dict[str, object]] = []
    thread_snaps: List[Dict[str, object]] = []
    n = 0
    while True:
        # dos tomas separadas 3 s: la segunda es la lectura "en vivo"
        _, text = adb.shell("top -b -n 2 -d 3 -m 25")
        n += 1
        (folder / f"top_{n:02d}.txt").write_text(text, encoding="utf-8")
        parsed = parse_top(text)
        if parsed["rows"]:
            samples.append(top_to_sample(parsed))
        if pid and n % 2 == 1:
            _, ttext = adb.shell(f"top -H -p {pid} -b -n 2 -d 3 -m 15")
            (folder / f"top_hilos_{n:02d}.txt").write_text(ttext, encoding="utf-8")
            tparsed = parse_top(ttext)
            if tparsed["rows"]:
                thread_snaps.append(tparsed)
        if time.time() - started >= args.seconds:
            break
    elapsed = time.time() - started
    mem1 = read_mem_state(adb)
    agg = aggregate_cpu(samples)
    report = format_cpu_report(agg, args.package, third)
    report += "\n\n" + format_thread_report(aggregate_threads(thread_snaps))
    bad = count_invalid_thread_readings(thread_snaps)
    if bad:
        report += f"\n  ({bad} lecturas de hilos descartadas por pasar de un nucleo entero: hilos que nacen y mueren durante la toma)"
    report += "\n\n" + format_mem_report(mem0, mem1, elapsed)
    (folder / "resumen.txt").write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"\nDatos guardados en {folder}")
    return 0 if agg["n"] else 1


def cmd_clean(adb, args, out: Path) -> int:
    targets = clean_targets(adb, args.package, args.keep or [])
    print(f"Se cerrarian {len(targets)} apps instaladas (no se tocan el juego, Termux, el teclado, el reloj/alarmas, el calendario ni el telefono):")
    for t in targets:
        print(f"  {t}")
    if args.dry_run:
        return 0
    print("\nAviso: una app cerrada no recibe mensajes ni notificaciones hasta que la abras de nuevo "
          "(por ejemplo WhatsApp). Usa --keep PAQUETE para conservar las que quieras.")
    confirm("Apreta Enter para cerrarlas.", args.yes)
    clean_background(adb, args.package, args.keep or [])
    return 0


def cmd_session(adb, args, out: Path) -> int:
    validate_package(args.package)
    device = device_summary(adb)
    if args.clean:
        print("Limpieza previa antes de empezar:")
        clean_background(adb, args.package, args.keep or [])
    if args.wait_game:
        if not _await_game(adb, args):
            return 1
    else:
        confirm("Abri el juego y jugalo normal durante toda la sesion. Apreta Enter para empezar.", args.yes)
    print(f"Sesion '{args.label}': {args.minutes:g} min en ventanas de {args.window}s.")
    rows = run_session(adb, args.package, args.minutes, args.window, out, args.label, device)
    summary = summarize_session(rows, args.window)
    print("\nResultado: " + session_verdict(summary))
    if summary:
        print(f"  FPS: {fmt(summary['fps_start'])} al inicio -> {fmt(summary['fps_end'])} al final "  # type: ignore[arg-type]
              f"({summary['fps_change_pct']:+.1f}%) | promedio {fmt(summary['avg_fps'])}"  # type: ignore[arg-type,str-format]
              f" | P99 {fmt(summary['p99_fps'])} | tirones {fmt(summary['stutter_pct_2x'])}%")  # type: ignore[arg-type]
        if summary["temp_rise_c"] is not None:
            print(f"  Temperatura: {summary['temp_rise_c']:+.1f} C durante la sesion")  # type: ignore[str-format]
        if summary["battery_drop_pct"] is not None:
            print(f"  Bateria: -{summary['battery_drop_pct']}% durante la sesion")
        for line in explain_drop(summary):
            print("  " + line)
        append_row_fields(out / "sessions.csv", SESSION_SUMMARY_FIELDS, {
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
            "label": args.label, "clean": args.clean, "minutes": args.minutes,
            "device": f"{device.get('manufacturer', '')} {device.get('model', '')}".strip(),
            **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in summary.items()},
        })
    return 0 if summary else 1


def cmd_ab_live(adb, args, out: Path, sleep: Callable[[float], None] = time.sleep) -> int:
    validate_package(args.package)
    device = device_summary(adb)
    cmd_on, cmd_off = LEVERS[args.lever]
    print(f"A/B en vivo de '{args.lever}': {args.pairs} pares de {args.window}s (ON y OFF alternados, sin reiniciar el juego).")
    print(f"  ON : adb shell {cmd_on}\n  OFF: adb shell {cmd_off}\n  Al terminar (o si cortas) se deja en OFF.")
    if args.wait_game:
        if not _await_game(adb, args):
            return 1
    else:
        confirm("Con el juego en pantalla y el personaje quieto, apreta Enter para empezar.", args.yes)
    v = run_ab_live(adb, args.package, args.lever, args.pairs, args.window, out, args.label, margin_pct=args.margin, sleep=sleep)
    print(f"\nResultado ({v['pairs']} pares validos): {v['verdict']}")
    if v["mean_rel_pct"] is not None:
        print(f"  Diferencia media por par: {v['mean_rel_pct']:+.1f}% (IC 95 %: {v['ci_low_pct']:+.1f}% a {v['ci_high_pct']:+.1f}%) | "
              f"ON gano en {v['wins']} de {v['pairs']} pares")
    if v.get("aborted"):
        print(f"  Aviso: la prueba se corto antes de tiempo ({v['aborted']}).")
    print("  (Margen minimo de mejora y bootstrap con semilla fija: criterios propios, declarados.)")
    append_row_fields(out / "ablive.csv", ABLIVE_SUMMARY_FIELDS, {
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"), "label": args.label, "lever": args.lever,
        "device": f"{device.get('manufacturer', '')} {device.get('model', '')}".strip(),
        **{k: (round(x, 2) if isinstance(x, float) else x) for k, x in v.items() if k in ABLIVE_SUMMARY_FIELDS},
    })
    return 0 if v["mean_rel_pct"] is not None else 1


def format_session_report(rows: List[Dict[str, str]]) -> str:
    lines = [f"{'sesion':<18}{'clean':>6}{'min':>5}{'FPS ini':>9}{'FPS fin':>9}{'cambio':>9}{'prom':>7}"
             f"{'P99':>6}{'tirones%':>10}{'dTemp':>7}{'bateria':>8}"]
    for r in rows:
        def f(key: str, d: int = 1) -> str:
            v = _num(r.get(key))
            return "-" if v is None else f"{v:.{d}f}"
        lines.append(f"{r['label']:<18}{('si' if r.get('clean') == 'True' else 'no'):>6}{f('minutes', 0):>5}"
                     f"{f('fps_start'):>9}{f('fps_end'):>9}{f('fps_change_pct'):>8}%{f('avg_fps'):>7}"
                     f"{f('p99_fps'):>6}{f('stutter_pct_2x'):>10}{f('temp_rise_c'):>7}{f('battery_drop_pct'):>8}")
    for r in rows:
        why = explain_drop({k: _num(v) for k, v in r.items() if k not in ("label", "clean", "device", "timestamp")})
        if why:
            lines.append(f"\nPor que cayo '{r['label']}':")
            lines.extend("  " + w for w in why)
    return "\n".join(lines)


def cmd_session_report(adb, args, out: Path) -> int:
    path = Path(args.csv) if args.csv else out / "sessions.csv"
    if not path.exists():
        print(f"No encontre {path}. Primero corre una sesion con: session PAQUETE")
        return 1
    print(format_session_report(load_rows(path)))
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _add_wait_options(sub_parser) -> None:
    sub_parser.add_argument("--wait-game", type=int, default=0, metavar="SEG",
                            help="esperar hasta SEG segundos a que abras el juego (en vez de usar sleep)")
    sub_parser.add_argument("--settle", type=int, default=0, metavar="SEG",
                            help="con --wait-game: segundos extra para llegar a la escena antes de medir")


# --------------------------------------------------------------------------
# Conexion con el celu y probe (matriz de capacidades, solo lectura)
# --------------------------------------------------------------------------

NO_DEVICE_HELP = (
    "No hay ningun celu conectado por adb (o se desconecto).\n"
    "  1) Mira que diga 'connected' con:  adb devices\n"
    "  2) Si no aparece: Ajustes > Opciones de desarrollador > Depuracion inalambrica,\n"
    "     y volve a hacer:  adb connect IP:PUERTO  (el puerto cambia cada vez; si se reinicio\n"
    "     Termux hay que reconectar).\n"
    "  3) Recien ahi, repeti el comando."
)

# Comandos que no hablan con el celu.
OFFLINE_COMMANDS = {"report", "sync", "session-report"}


def adb_online(adb) -> bool:
    """True si el celu responde a un comando trivial. Distingue 'adb desconectado' de 'el juego no esta'."""
    try:
        rc, out = adb.shell("echo ft_ok", timeout=15)
    except SystemExit:
        raise
    return rc == 0 and "ft_ok" in out


PROBE_STATES = ("ok", "permission_denied", "unsupported", "empty", "wrong_format", "error")
_DENIED = ("permission denied", "permission denial", "securityexception", "not allowed")
_UNSUPPORTED = ("not found", "unknown command", "no shell command implementation",
                "can't find service", "no such file", "unknown option", "not supported")


def classify_probe(rc: int, text: str, parser: Optional[Callable[[str], object]] = None) -> str:
    """Estado cerrado de una sonda. `parser` valida el formato: si devuelve vacio, es wrong_format."""
    low = (text or "").lower()
    if rc == 124:
        return "error"
    if any(k in low for k in _DENIED):
        return "permission_denied"
    if any(k in low for k in _UNSUPPORTED):
        return "unsupported"
    if rc != 0:
        return "error"
    if not (text or "").strip():
        return "empty"
    if parser is not None and not parser(text):
        return "wrong_format"
    return "ok"


def _parse_thermal_temps(text: str) -> List[Dict[str, object]]:
    items = []
    for m in re.finditer(r"Temperature\{mValue=(-?[\d.]+), mType=(\d+), mName=([^,}]+)", text):
        items.append({"name": m.group(3).strip(), "type": int(m.group(2)), "celsius": float(m.group(1))})
    return items


def _parse_fixed_perf(text: str) -> bool:
    return "set-fixed-performance-mode-enabled" in text


def _parse_game_manager(text: str) -> bool:
    return "GameManagerService" in text


def _parse_nonempty_lines(text: str) -> bool:
    return bool(text.strip())


OEM_PROPS = {
    "ro.build.version.oneui": "Samsung One UI",
    "ro.miui.ui.version.name": "Xiaomi MIUI",
    "ro.mi.os.version.name": "Xiaomi HyperOS",
    "ro.build.version.opporom": "OPPO ColorOS",
    "ro.build.version.oplusrom": "OPPO/OnePlus/realme OxygenOS/ColorOS",
    "ro.vivo.os.version": "vivo Funtouch/OriginOS",
    "ro.build.version.emui": "Huawei EMUI",
    "ro.magic.version": "Honor MagicOS",
    "ro.build.version.realmeui": "realme UI",
    "ro.transsion.os.version": "Transsion (Infinix/Tecno/itel)",
}

# Propiedades que se guardan; el resto del getprop (serie, IMEI, etc.) no se guarda.
PROBE_PROPS = (
    "ro.product.manufacturer", "ro.product.brand", "ro.product.model", "ro.product.device",
    "ro.build.version.release", "ro.build.version.sdk", "ro.build.version.security_patch",
    "ro.soc.manufacturer", "ro.soc.model", "ro.board.platform", "ro.hardware",
    "ro.product.cpu.abi", "ro.surface_flinger.max_frame_buffer_acquired_buffers",
) + tuple(OEM_PROPS)

# (nombre, comando, parser de formato). Todas son de solo lectura.
PROBES = (
    ("props", "getprop", lambda t: bool(re.search(r"\[ro\.product\.model\]", t))),
    ("display", "dumpsys display", lambda t: bool(re.findall(r"\bfps=\d", t))),
    ("game_manager", "dumpsys game", _parse_game_manager),
    ("game_cmd", "cmd game help", _parse_nonempty_lines),
    ("game_overlay", "device_config list game_overlay", None),
    ("thermal_service", "dumpsys thermalservice", lambda t: bool(_parse_thermal_temps(t))),
    ("thermal_sysfs", "cat /sys/class/thermal/thermal_zone0/temp", lambda t: t.strip().lstrip("-").isdigit()),
    ("cpu_freq", CPU_FREQ_CMD, lambda t: bool(parse_cpu_freqs(t))),
    ("psi_memory", "cat /proc/pressure/memory", lambda t: bool(parse_pressure(t))),
    ("top", "top -b -n 1 -m 3", lambda t: "PID" in t or "%cpu" in t.lower()),
    ("timestats", "dumpsys SurfaceFlinger --timestats -dump", _parse_nonempty_lines),
    ("power_cmd", "cmd power help", _parse_fixed_perf),
    ("battery", "dumpsys battery", lambda t: "level:" in t),
)


def run_probe(adb) -> Dict[str, object]:
    """Corre todas las sondas y devuelve la matriz de capacidades con evidencia."""
    caps: Dict[str, Dict[str, object]] = {}
    raw: Dict[str, str] = {}
    for name, cmd, parser in PROBES:
        rc, text = adb.shell(cmd, timeout=40)
        raw[name] = text
        caps[name] = {
            "state": classify_probe(rc, text, parser),
            "rc": rc,
            "evidence": "\n".join(text.strip().splitlines()[:12])[:1200],
        }
    props = {}
    for m in re.finditer(r"\[([^\]]+)\]: \[([^\]]*)\]", raw.get("props", "")):
        if m.group(1) in PROBE_PROPS:
            props[m.group(1)] = m.group(2)
    caps["props"]["evidence"] = "(solo propiedades seleccionadas, ver 'props')"
    oem = sorted({label for key, label in OEM_PROPS.items() if props.get(key)})
    rates = sorted({round(float(x)) for x in re.findall(r"\bfps=(\d+(?:\.\d+)?)", raw.get("display", ""))})
    freqs = parse_cpu_freqs(raw.get("cpu_freq", ""))
    cores = [l for l in raw.get("cpu_freq", "").splitlines() if re.match(r"^cpu\d+\s+\d+\s+\d+", l.strip())]
    max_by_core = [int(l.split()[2]) // 1000 for l in cores]
    thermal = _parse_thermal_temps(raw.get("thermal_service", ""))
    sdk = props.get("ro.build.version.sdk", "")
    sdk_i = int(sdk) if sdk.isdigit() else None
    return {
        "schema": 1,
        "when": dt.datetime.now().isoformat(timespec="seconds"),
        "device": {
            "manufacturer": props.get("ro.product.manufacturer", ""),
            "brand": props.get("ro.product.brand", ""),
            "model": props.get("ro.product.model", ""),
            "android": props.get("ro.build.version.release", ""),
            "sdk": sdk,
            "security_patch": props.get("ro.build.version.security_patch", ""),
            "soc": props.get("ro.soc.model") or props.get("ro.board.platform", ""),
            "soc_maker": props.get("ro.soc.manufacturer", ""),
            "hardware": props.get("ro.hardware", ""),
            "abi": props.get("ro.product.cpu.abi", ""),
            "oem_layer": oem,
            "refresh_rates_hz": rates,
            "cpu_max_mhz_by_core": max_by_core,
            "cpu_clusters": len(set(max_by_core)),
            "thermal_sensors": sorted({t["name"] for t in thermal}),
        },
        "levers": {
            "game_mode_interventions": _ok_if(sdk_i is not None and sdk_i >= 33 and caps["game_cmd"]["state"] == "ok",
                                              sdk_i is not None and sdk_i >= 31 and caps["game_cmd"]["state"] == "ok"),
            "fps_throttle_api": "expected" if sdk_i is not None and sdk_i >= 33 else "not_expected",
            "fixed_performance_mode": "available" if caps["power_cmd"]["state"] == "ok" else "not_available",
        },
        "capabilities": caps,
        "props": props,
        "cpu_freq_now": freqs,
    }


def _ok_if(full: bool, partial: bool) -> str:
    return "expected" if full else ("partial" if partial else "not_expected")


def format_probe(result: Dict[str, object]) -> str:
    d = result["device"]
    lines = [
        "Dispositivo:",
        f"  {d['manufacturer']} {d['model']} | Android {d['android']} (API {d['sdk']}) | parche {d['security_patch'] or '?'}",
        f"  Chip: {d['soc'] or d['hardware'] or '?'} ({d['soc_maker'] or 'fabricante no informado'}) | nucleos: "
        f"{len(d['cpu_max_mhz_by_core'])} en {d['cpu_clusters']} grupo(s) de frecuencia {d['cpu_max_mhz_by_core']}",
        f"  Capa del fabricante: {', '.join(d['oem_layer']) or 'no detectada (puede ser Android casi puro)'}",
        f"  Tasas de refresco: {d['refresh_rates_hz'] or 'no detectadas'} Hz",
        "",
        "Capacidades (lo que el shell puede leer aca):",
    ]
    labels = {
        "props": "propiedades del sistema", "display": "pantalla / refresco", "game_manager": "Game Manager",
        "game_cmd": "comando `cmd game`", "game_overlay": "game_overlay (device_config)",
        "thermal_service": "temperaturas (thermalservice)", "thermal_sysfs": "temperaturas (sysfs)",
        "cpu_freq": "frecuencias de CPU", "psi_memory": "presion de memoria (PSI)", "top": "`top` (CPU por proceso)",
        "timestats": "FPS (timestats)", "power_cmd": "`cmd power` (modo fijo)", "battery": "bateria",
    }
    names = {"ok": "OK", "permission_denied": "SIN PERMISO", "unsupported": "NO EXISTE", "empty": "VACIO",
             "wrong_format": "FORMATO DISTINTO", "error": "ERROR"}
    for key, info in result["capabilities"].items():
        lines.append(f"  [{names[info['state']]:>16}] {labels.get(key, key)}")
    lv = result["levers"]
    lines += [
        "",
        "Palancas (hipotesis segun version y comandos; se confirman midiendo, no con esto):",
        f"  Game Mode con intervenciones: {lv['game_mode_interventions']}",
        f"  Tope de FPS por API (Android 13+): {lv['fps_throttle_api']}",
        f"  Modo de rendimiento fijo: {lv['fixed_performance_mode']}",
    ]
    return "\n".join(lines)


def cmd_probe(adb, args, out: Path) -> int:
    result = run_probe(adb)
    print(format_probe(result))
    folder = out / "probe" / _stamp()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "probe.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nGuardado en {folder / 'probe.json'}")
    print("(No incluye numero de serie ni otros identificadores: solo propiedades de modelo, chip y version.)")
    states = {i["state"] for i in result["capabilities"].values()}
    if "ok" not in states:
        print("AVISO: ninguna sonda respondio bien. Revisa la conexion con `adb devices`.")
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ft_lab", description="FrameTuner Lab - Fase 0")
    p.add_argument("--serial", help="serie del dispositivo (adb -s)")
    p.add_argument("--adb", default="adb", help="ruta del binario adb")
    p.add_argument("--out", default="lab_out", help="carpeta de resultados")
    p.add_argument("--yes", action="store_true", help="no pedir confirmaciones")
    p.add_argument("--sync", action="store_true",
                   help="al terminar el comando, subir lab_out/ a la rama lab-results del repo")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("probe", help="que puede leer/hacer el shell en ESTE celu (solo lectura, sirve en cualquier Android)")
    s.set_defaults(func=cmd_probe)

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
                   help="ej: fps=30 | downscale=0.7 | fps=30,downscale=0.7 | clean | fps=30,clean (repetible)")
    s.add_argument("--seconds", type=int, default=60)
    s.add_argument("--warmup", type=int, default=20)
    s.add_argument("--repeat", type=int, default=2)
    s.add_argument("--cooldown", type=int, default=0)
    s.add_argument("--sample-every", type=int, default=10)
    s.add_argument("--auto-restart", action="store_true",
                   help="reinicia con am/monkey (solo sirve si el juego arranca directo en partida)")
    s.add_argument("--launch-wait", type=int, default=25)
    s.add_argument("--keep", action="append", help="con la config 'clean': app a conservar (repetible)")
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

    s = sub.add_parser("diagnose", help="mientras jugas, ver quien consume CPU, el hilo mas cargado y la memoria")
    s.add_argument("package")
    s.add_argument("--seconds", type=int, default=60)
    s.add_argument("--interval", type=int, default=10, help="(sin efecto; se mantiene por compatibilidad)")
    _add_wait_options(s)
    s.set_defaults(func=cmd_diagnose)

    s = sub.add_parser("clean", help="cerrar las apps de fondo (limpieza previa)")
    s.add_argument("package", help="el juego (no se cierra)")
    s.add_argument("--keep", action="append", help="app a conservar (repetible)")
    s.add_argument("--dry-run", action="store_true", help="solo mostrar que se cerraria")
    s.set_defaults(func=cmd_clean)

    s = sub.add_parser("session", help="sesion larga: FPS y temperatura minuto a minuto")
    s.add_argument("package")
    s.add_argument("--minutes", type=float, default=20)
    s.add_argument("--window", type=int, default=60, help="segundos por ventana de medicion")
    s.add_argument("--label", default="sesion")
    s.add_argument("--clean", action="store_true", help="limpieza previa antes de empezar")
    s.add_argument("--keep", action="append", help="app a conservar en la limpieza (repetible)")
    _add_wait_options(s)
    s.set_defaults(func=cmd_session)

    s = sub.add_parser("ab-live", help="alternar una palanca ON/OFF en la misma sesion y comparar por pares")
    s.add_argument("package")
    s.add_argument("--lever", choices=sorted(LEVERS), default="fixed-perf")
    s.add_argument("--pairs", type=int, default=8, help="pares ON/OFF (cada ventana dura --window segundos)")
    s.add_argument("--window", type=int, default=60)
    s.add_argument("--margin", type=float, default=5.0, help="mejora minima (%%) para declarar MEJORA")
    s.add_argument("--label", default="ablive")
    _add_wait_options(s)
    s.set_defaults(func=cmd_ab_live)

    s = sub.add_parser("session-report", help="comparar las sesiones guardadas")
    s.add_argument("--csv")
    s.set_defaults(func=cmd_session_report)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    out = Path(args.out)
    adb = Adb(args.serial, args.adb)
    try:
        if args.command not in OFFLINE_COMMANDS and not adb_online(adb):
            print(NO_DEVICE_HELP)
            return 3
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
