# Fase 0: resultados de la primera ronda

Equipo: Samsung SM-A055M (A05), Android 15 (API 35), MediaTek MT6769V/CZ (Helio G85), pantalla de 60 Hz.
Juego: Oxide: Survival Island (`com.catsbit.oxidesurvivalisland`). Se corrió desde el propio celu con Termux + depuración inalámbrica.
Estado: **datos de una sola corrida por caso, con ruido entre repeticiones comparable al efecto. No son conclusiones firmes.**

## Lo que quedó comprobado

- **Medir funciona.** `dumpsys SurfaceFlinger --timestats` entrega histogramas por juego; el lector los parsea bien (el total de frames coincide con el dump). Formato real: `presentToPresent histogram`, `layerName = SurfaceView[...]`, `packageName =` vacío (se identifica por el nombre de la capa).
- **Game Manager existe** y `cmd game list-modes` responde: modos `[standard, custom]` antes de configurar nada.
- **El sistema acepta la configuración.** Tras `apply --fps 30`, `dumpsys game` lista los modos 2 y 3 con `Fps:30`.
- **El tope de FPS parece aplicarse tras reiniciar el juego** (promedio ~28 FPS con tope contra ~41 sin tope). En vivo, sin reiniciar, no se pudo comprobar.
- **`gameMode` en `timestats` queda en `Unsupported`** siempre (también con la configuración aplicada), así que no sirve como señal en este equipo.

## Mediciones (juego reiniciado, misma escena)

| Caso | Promedio | P90 | P99 | Tirones |
|---|---|---|---|---|
| Sin cambios | 41.5 | 30.3 | 15.2 | 33.5 % |
| Resolución 70 % | 31.0 | 20.0 | 5.0 | 35.8 % |
| Tope 30 FPS | 28.2 | 20.0 | 2.2 | 41.8 % |

Otras corridas sin cambios dieron 46.6 y 47.6 de promedio, y una "restaurada" dio 27.6: la variación entre corridas es grande.

## Lectura honesta

- En esta escena el juego ya anda cerca de 60 FPS la mayor parte del tiempo; limitar a 30 no mejora la fluidez (empeoró el ritmo de frames).
- Bajar la resolución al 70 % no mejoró nada: el juego probablemente está limitado por CPU (Helio G85), no por GPU. No se confirmó que la reducción se haya aplicado (falta ver `Scaling` en `dumpsys game`).
- El tope de FPS es una herramienta de batería/calor, no de FPS. Para mejorar FPS la palanca es la resolución, y hay que probarla en un juego limitado por GPU.

## Pendiente

1. Repetir con `restart-test --repeat 3` (intercalado) para separar efecto de ruido.
2. Probar con un juego pesado en gráficos.
3. Medir batería/temperatura en sesiones largas (la temperatura que se mide es la de la batería, no la del procesador).
4. Confirmar con `dumpsys game` que `downscaleFactor` queda registrado (`Scaling:0.7`).
