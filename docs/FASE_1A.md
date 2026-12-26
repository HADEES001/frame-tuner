# Fase 1A: ¿hay algo que mejore de verdad?

Objetivo: antes de construir la app, encontrar palancas que den un cambio **que se vea**, medido con el laboratorio.
Qué cuenta como cambio real (lo mide el `report` con el veredicto `mejora`, no solo a ojo):

- FPS promedio +10 % o más, **o**
- tirones (frames lentos) a la mitad / P99 claramente mejor, **o**
- en sesiones largas, que el rendimiento deje de caer (o caiga mucho menos), o menos calor / menos batería.

Si ninguna palanca llega a eso en el equipo de prueba, no se construye la app sobre ella.

Todos los comandos se corren en Termux, en `~/frame-tuner` (primero `git pull`). Con el celu sin cargador, brillo fijo y la misma escena del juego en cada prueba.
Reemplazá `PAQUETE` por el del juego (en el A05 de prueba: `com.catsbit.oxidesurvivalisland`).

## Paso 0 (siempre primero): conexion y `probe`

Antes de cualquier prueba, el lab ahora chequea solo que el celu este conectado. Si no lo esta,
corta con un mensaje claro en vez de decir "el juego no aparecio". Para ver que puede hacer
FrameTuner en *este* celu (sirve igual en cualquier Android):

```
cd ~/frame-tuner && git pull
python3 lab/ft_lab.py probe
```

Es solo lectura. Guarda `lab_out/probe/<fecha>/probe.json` con modelo, chip, version de Android,
capa del fabricante, tasas de refresco y, por cada capacidad, un estado: OK, SIN PERMISO, NO EXISTE,
VACIO, FORMATO DISTINTO o ERROR. No guarda numero de serie. Si lo queres compartir, subilo con `sync`.

## Paso 1. Diagnóstico: ¿quién usa la CPU mientras jugás? (3 minutos)

```
python3 lab/ft_lab.py --yes diagnose PAQUETE --seconds 60 --wait-game 120 --settle 30
```

Abrí el juego y entrá a la escena. Tarda unos 90 segundos de medición, después de la espera. Lee la CPU con `top` en vivo (en el A05, `dumpsys cpuinfo` devuelve datos atrasados, por eso ya no se usa). El resumen trae:

- **CPU por categoría**: el juego, nuestra medición (Termux/adb/top), otras apps instaladas y sistema, como % del total de la CPU.
- **Hilos del juego**: si un hilo está casi al tope de un núcleo (>= 85 %), es compatible con un límite de CPU de un solo hilo. Es una hipótesis, no una prueba.
- **Memoria**: RAM disponible, swap usado, presión de memoria (PSI, si el celu la deja leer) y páginas por segundo de swap durante la medición.

Lectura: si "otras apps" es chico (menos de 3-4 %) la limpieza previa casi no libera CPU, pero igual puede liberar RAM; mirá la sección de memoria antes de descartar el paso 2.

## Paso 2. Limpieza previa contra base (≈ 35 minutos)

Cierra las apps de fondo antes de cada medición y la compara contra no hacerlo, intercalado y repetido:

```
python3 lab/ft_lab.py --yes restart-test PAQUETE --config clean --auto-restart --launch-wait 60 --warmup 40 --seconds 40 --repeat 3 --cooldown 30
python3 lab/ft_lab.py report
```

`clean` cierra (`force-stop`) las apps instaladas, **menos** el juego, Termux, el teclado, el reloj/alarmas, el calendario, el teléfono y los contactos/mensajes. No borra datos. Aviso: una app cerrada no recibe notificaciones hasta que la abras de nuevo (WhatsApp, por ejemplo); `--keep com.whatsapp` la conserva.
Para ver qué se cerraría sin hacerlo: `python3 lab/ft_lab.py clean PAQUETE --dry-run`.

## Paso 3. Sesión larga: ¿por qué cae el rendimiento? (15-20 minutos)

En el A05, el A contra A del 20/12 mostró una caída sostenida sin reiniciar el juego: 43 → 26 → 24 → 20 → 19 → 18 FPS en ~8 minutos. La sesión mide una ventana por minuto y registra, junto con los FPS, lo que permite separar las causas:

- **Frecuencia de la CPU** (núcleos grandes y chicos, como % de su máximo; promedio de 5 lecturas por ventana).
- **Temperatura** de CPU y de piel (`thermalservice`); el estado térmico; la batería.
- **Memoria:** RAM libre, swap usado, presión (PSI) y páginas por segundo hacia el swap.

Corré el comando **primero** y después entrá al juego y quedate en la escena, sin volver a Termux hasta el final (al volver, el juego recarga):

```
python3 lab/ft_lab.py --yes session PAQUETE --minutes 15 --label normal --wait-game 180 --settle 40
python3 lab/ft_lab.py session-report
```

Si la caída es de 10 % o más, el resumen cruza esa caída con los cambios del sistema y dice cuáles la acompañan (criterios propios y declarados en cada línea):

- frecuencias que bajan 15 % o más → compatible con limitación por calor o política del fabricante;
- temperatura de CPU que sube 8 °C o más;
- swap que crece 300 MB o más, o presión de memoria de 5 % o más y creciente → presión de memoria;
- si no cambia nada de eso → la caída apunta al propio juego (hipótesis).

Con `Ctrl+C` se corta antes y se resume lo medido hasta ahí. Para comparar con limpieza previa: dejá enfriar 10-15 minutos y repetí con `--clean --label limpio`.

## Paso 4. A/B en vivo: ¿una palanca cambia algo de verdad? (≈ 17 minutos)

Las sesiones del 20/12 mostraron que el nivel de FPS del juego cambia entre sesiones por razones que no controlamos (45, 43 → 18 y ~30 en tres corridas). Por eso las palancas se comparan **dentro de la misma sesión**, alternando ON y OFF cada minuto sin reiniciar el juego, y analizando la diferencia por pares.

```
python3 lab/ft_lab.py --yes ab-live PAQUETE --lever fixed-perf --pairs 8 --window 60 --wait-game 180 --settle 40
```

Corré el comando primero, entrá al juego, esperá que cargue y dejá el personaje quieto. No vuelvas a Termux hasta el final (al volver, el juego recarga).

- **Palanca `fixed-perf`:** `cmd power set-fixed-performance-mode-enabled true|false`. Fija la CPU/GPU en un punto sostenible, no en el máximo. Android lo documenta como herramienta de desarrollo. Se restaura a OFF siempre: al terminar, si cortás con Ctrl+C o ante un error. Si algo falla, apagala a mano con `adb shell cmd power set-fixed-performance-mode-enabled false`.
- **Diseño:** 8 pares; el orden se invierte en cada par (OFF-ON, ON-OFF, ...) para repartir la deriva lenta del juego por igual.
- **Veredicto:** diferencia relativa por par, intervalo de confianza del 95 % por bootstrap y un margen mínimo de mejora (5 %, cambiable con `--margin`). Dice MEJORA, mejora pequeña, EMPEORA, sin efecto distinguible, no concluyente o repetir. El margen y el bootstrap son criterios propios, declarados.
- **Sirve solo para palancas que no exigen reiniciar el juego.** El tope de FPS y el escalado de Game Mode exigen reinicio y no entran acá.
- Los datos quedan en `lab_out/ablive_*.csv` (una fila por ventana, con frecuencias, temperaturas y memoria) y el resumen en `lab_out/ablive.csv`.

## Qué mandar de vuelta

El texto de `diagnose` (paso 1), el `report` (paso 2) y el `session-report` (paso 3). Con eso se decide qué palancas entran en la app de la Fase 1B.

## Limitaciones

- Medir desde el mismo celu agrega carga (Termux/adb); el paso 1 la cuantifica.
- Las temperaturas de CPU/GPU dependen de que el equipo las exponga en `dumpsys thermalservice`; si no, se usa la de la batería.
- Los porcentajes de `diagnose` son sobre el total de la CPU (todos los núcleos juntos).
- Un solo juego y un solo equipo: lo que no mejore acá puede mejorar en otro.
