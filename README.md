# FrameTuner

Un "técnico" para el rendimiento de juegos en Android: mide cómo corre cada juego en **tu** celular, aplica solo los ajustes que de verdad ayudan y te muestra el antes y el después.

> **Estado: Fase 0 (laboratorio).** Todavía no hay app. Lo que hay es una herramienta de línea de comandos para comprobar en un celular real qué se puede medir y qué ajustes aplican. Nada de lo que sigue en "Hoja de ruta" está construido.

## Por qué existe

Los "game boosters" suelen prometer sin probar: limpian RAM (que casi no cambia los FPS), no muestran resultados y muchos ni siquiera funcionan fuera de su marca. FrameTuner apunta a lo contrario:

- **Probar, no prometer.** Cada ajuste se mide: FPS promedio, P90/P99 (estabilidad), tirones y temperatura, antes y después.
- **Solo palancas oficiales.** Usa las intervenciones de *Game Mode* de Android (tope de FPS y reducción de resolución). No toca archivos del juego ni inyecta nada, así que no arriesga baneos.
- **Honesto por dispositivo.** Cada función se activa solo donde se comprobó que anda. No promete lo imposible (por ejemplo, no puede subir los FPS por encima de lo que el juego ya genera).
- **Solo Android.** iOS no permite tocar el rendimiento de juegos de terceros.

## Qué se sabe y qué falta comprobar

| Tema | Estado |
|---|---|
| Android documenta tope de FPS (Android 13+) y reducción de resolución por juego vía `device_config game_overlay` | Documentado por Google |
| La reducción de resolución exige reiniciar el juego | Documentado por Google |
| Un juego que declara soporte de Game Mode API ignora estas intervenciones | Documentado por Google |
| Los comandos funcionan con permisos de shell (lo que dan adb y Shizuku) | **A comprobar** |
| El tope de FPS aplica sin reiniciar el juego | **A comprobar** |
| `dumpsys SurfaceFlinger --timestats` da P90/P99 del juego en un Samsung (A05/A04) | **Sí funciona** (ver [resultados](docs/RESULTADOS_FASE_0.md)) —  **A comprobar** |
| Samsung (One UI) respeta estas intervenciones | **A comprobar** |

## Hoja de ruta

0. **Laboratorio (acá estamos).** Comprobar medición y ajustes en un Samsung (primera ronda hecha en un A05; ver [resultados](docs/RESULTADOS_FASE_0.md)). Ver [`docs/FASE_0.md`](docs/FASE_0.md).
1. **App Android (MVP).** Monitor de FPS/temperatura, perfiles por juego y *Auto-Tune* (prueba combinaciones al abrir el juego y se queda con la mejor), todo vía Shizuku.
2. **Anticipación térmica y técnico con IA.** Baja el tope un poco antes de que el sistema te tire el rendimiento; un modelo local explica el informe después de jugar (el código calcula los números, el modelo solo los explica).
3. **Perfiles comunitarios** por modelo de celular y juego.

Fuera de alcance: upscaling propio (lo resuelven los fabricantes de chips), limpieza de RAM "mágica" y cualquier modificación de archivos de juegos.

## Probar la Fase 0

Requisitos: Python 3.9+ y `adb` (Android platform-tools). Solo se usa la biblioteca estándar.

```bash
python3 lab/ft_lab.py info                       # datos del celu y soporte de Game Mode
python3 lab/ft_lab.py measure com.ejemplo.juego  # FPS, P90, P99 y temperatura
python3 lab/ft_lab.py live-test com.ejemplo.juego --fps 30
python3 lab/ft_lab.py report
```

La guía completa, con las condiciones de prueba y los criterios para decidir si seguimos, está en [`docs/FASE_0.md`](docs/FASE_0.md).

Tests de la herramienta:

```bash
python3 -m unittest discover -s lab/tests -v
```

## Licencia

Pendiente de definir.
