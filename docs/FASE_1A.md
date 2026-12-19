# Fase 1A: ¿hay algo que mejore de verdad?

Objetivo: antes de construir la app, encontrar palancas que den un cambio **que se vea**, medido con el laboratorio.
Qué cuenta como cambio real (lo mide el `report` con el veredicto `mejora`, no solo a ojo):

- FPS promedio +10 % o más, **o**
- tirones (frames lentos) a la mitad / P99 claramente mejor, **o**
- en sesiones largas, que el rendimiento deje de caer (o caiga mucho menos), o menos calor / menos batería.

Si ninguna palanca llega a eso en el equipo de prueba, no se construye la app sobre ella.

Todos los comandos se corren en Termux, en `~/frame-tuner` (primero `git pull`). Con el celu sin cargador, brillo fijo y la misma escena del juego en cada prueba.
Reemplazá `PAQUETE` por el del juego (en el A05 de prueba: `com.catsbit.oxidesurvivalisland`).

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

## Paso 3. Sesión larga: ¿cae el rendimiento con el calor? (2 × 25 minutos)

Mide una ventana por minuto durante 20 minutos: FPS, P99, tirones, temperaturas (batería y, si el equipo las informa, CPU/GPU/piel) y batería.

```
python3 lab/ft_lab.py --yes session PAQUETE --minutes 20 --label normal --wait-game 180 --settle 40
```

Dejá enfriar el celu 10-15 minutos y repetí con limpieza previa:

```
python3 lab/ft_lab.py --yes session PAQUETE --minutes 20 --label limpio --clean --wait-game 180 --settle 40
python3 lab/ft_lab.py session-report
```

El `session-report` compara cuánto cambia el FPS entre el inicio y el final de cada sesión (`cambio`), el promedio, el P99, los tirones, cuánto subió la temperatura y cuánta batería se gastó.
Con `Ctrl+C` se corta antes y se resume lo medido hasta ahí.

## Qué mandar de vuelta

El texto de `diagnose` (paso 1), el `report` (paso 2) y el `session-report` (paso 3). Con eso se decide qué palancas entran en la app de la Fase 1B.

## Limitaciones

- Medir desde el mismo celu agrega carga (Termux/adb); el paso 1 la cuantifica.
- Las temperaturas de CPU/GPU dependen de que el equipo las exponga en `dumpsys thermalservice`; si no, se usa la de la batería.
- Los porcentajes de `diagnose` son sobre el total de la CPU (todos los núcleos juntos).
- Un solo juego y un solo equipo: lo que no mejore acá puede mejorar en otro.
