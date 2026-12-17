# Fase 0: guía de pruebas en un Samsung (A05 / A04)

Objetivo: saber, con datos reales, si FrameTuner se puede hacer. Respondemos cuatro preguntas:

1. ¿Podemos medir FPS y estabilidad (P90/P99) de un juego de terceros sin root?
2. ¿Los comandos de Game Mode se aplican en este celular (Samsung, One UI)?
3. ¿El tope de FPS aplica **en vivo**, sin reiniciar el juego?
4. ¿Cuánto mejoran estabilidad y temperatura al aplicarlos?

## Qué necesitás

- El celular de pruebas (Samsung; el usado hasta ahora es un A05, SM-A055M, Android 15) y una PC con Python 3.9+ y `adb` ([platform-tools](https://developer.android.com/tools/releases/platform-tools)) en el mismo Wi-Fi.
- Un juego instalado que cargue bastante el celular (3D, con partidas o escenas repetibles).

> Se recomienda correr la herramienta **desde una PC por Wi-Fi**. Si la corrés desde el propio celu (por ejemplo con Termux), la herramienta consume CPU y batería y distorsiona la medición.

## 1. Conectar el celular

1. En el celular: *Ajustes > Acerca del teléfono > Información de software* y tocá 7 veces "Número de compilación" para activar las opciones de desarrollador.
2. *Opciones de desarrollador > Depuración inalámbrica*: activala y elegí "Vincular dispositivo con código".
3. En la PC: `adb pair IP:PUERTO` (con el código de 6 dígitos) y después `adb connect IP:PUERTO_DE_DEPURACION`.
4. Comprobá con `adb devices`.

Se prefiere la conexión inalámbrica a la de cable: cargar por USB agrega calor y distorsiona las pruebas térmicas.

Para encontrar el nombre de paquete del juego: `adb shell pm list packages -3`.

## 2. Reconocimiento

```bash
python3 lab/ft_lab.py info com.ejemplo.juego
```

Mirá la versión de Android y los avisos. Una advertencia importante: el **tope de FPS por intervención requiere Android 13**; en Android 12 solo existe en algunos equipos. En un equipo con Android 12 probablemente solo se pueda probar la reducción de resolución (en el A05 con Android 15 no aplica esta limitación). Con la pantalla de 60 Hz (a confirmar con `info`), los topes disponibles serían 60 y 30.

## 3. Condiciones de prueba (importan mucho)

- Celu **sin cargar** (conexión inalámbrica), batería arriba del 50 %, brillo y volumen fijos.
- Mismas condiciones térmicas al arrancar cada medición (los resultados guardan la temperatura inicial y final).
- Cerrá las demás apps. No uses el celular mientras se mide.
- Misma escena o mismo tramo de partida en todas las mediciones.
- Desactivá el *Game Booster* de Samsung para ese juego: puede pisar los ajustes.
- Si el juego se mantiene en 30 FPS o menos, un tope de 30 no va a mostrar nada ("INCONCLUSO"). En ese caso la palanca útil es la resolución.

## 4. Pruebas

**A. Línea base (repetir 3 veces).** Sirve para conocer la variación natural.

```bash
python3 lab/ft_lab.py measure com.ejemplo.juego --seconds 60 --label baseline
```

**B. ¿Aplica en vivo el tope de FPS?** Mide, aplica el tope sin reiniciar, mide de nuevo, restaura y mide una tercera vez.

```bash
python3 lab/ft_lab.py live-test com.ejemplo.juego --fps 30
```

**C. Comparación con reinicio** (necesario para la resolución). Intercala las configuraciones para reducir el sesgo por calentamiento.

```bash
python3 lab/ft_lab.py restart-test com.ejemplo.juego \
  --config fps=30 --config downscale=0.7 --config fps=30,downscale=0.7 \
  --seconds 60 --repeat 2 --cooldown 120
```

Cada vez te va a pedir que cierres y abras el juego y entres a la escena de prueba.

**D. Resumen.**

```bash
python3 lab/ft_lab.py report
```

Si algo se interrumpe a mitad de camino: `python3 lab/ft_lab.py reset com.ejemplo.juego` deja el juego como estaba.

## 5. Qué mandarme

La carpeta `lab_out/` completa: `runs.csv`, `raw/` (los dumps crudos) e `info/`. Los dumps crudos son clave: el formato de `timestats` está tomado de la documentación de Google y puede haber diferencias en Samsung; con un dump real ajusto el lector.

## 6. Cómo decidimos

| Resultado | Decisión |
|---|---|
| Se obtiene P99 del juego **y** al menos una palanca mejora P99 o temperatura más que la variación entre repeticiones | **Seguimos** con la app (Fase 1) |
| Se mide y se aplica, pero no hay mejora | El juego está limitado por CPU o ya está estable. Probar otro juego y otro tipo de escena antes de concluir |
| No se puede medir en el celu de pruebas | Ajustar el lector con el dump real; si sigue sin datos, evaluar otra fuente de medición |
| Los ajustes no aplican en Samsung | Probar en otra marca antes de descartar. El producto activaría la función solo en dispositivos donde se comprobó que anda |

## Limitaciones de esta fase

- Es un solo celular de gama baja: sirve para validar el método, no para generalizar.
- La herramienta mide con `adb`; la app futura usará Shizuku, que da los mismos permisos de shell.
- `timestats` agrega una sobrecarga mínima y se desactiva al terminar cada medición.

## Guardar y compartir los datos de cada prueba

Todo lo que mide el laboratorio queda en `lab_out/` (`runs.csv`, volcados crudos en `raw/`, datos del celu en `info/`).
Para que yo lo vea sin que copies nada, subilo al repo, a la rama aparte `lab-results` (no toca tu rama `main` ni tus archivos):

```
python3 lab/ft_lab.py sync                 # sube lab_out/ a data/<marca_modelo>/ en la rama lab-results
python3 lab/ft_lab.py --sync measure ...   # cualquier comando, y al terminar sincroniza solo
```

- Hace falta correrlo desde un clon del repo (`git clone https://github.com/HADEES001/frame-tuner`) y tener Git con acceso a GitHub (sesion iniciada o token).
- La carpeta se llama por marca y modelo; el numero de serie del celu no se sube.
- Repetir `sync` es seguro: solo agrega lo nuevo.
- Si no queres subir nada, `sync --no-push` hace solo el commit local de prueba.


## Probar todo desde el propio celu (sin PC): Termux

1. Instalar Termux desde GitHub o F-Droid (no la versión de Play Store). En Android 7+ usar el APK `android-7 ... universal`.
2. En Termux: `pkg update`, luego `pkg install python git android-tools`, luego `git clone https://github.com/HADEES001/frame-tuner`. (Si `adb` da `CANNOT LINK EXECUTABLE`, correr `pkg upgrade`.)
3. Activar Opciones de desarrollador y **Depuración inalámbrica** (con Wi-Fi). Poner Ajustes y Termux en **pantalla dividida**, tocar *Vincular con código* y correr `adb pair IP:PUERTO_DEL_CODIGO` (IP real, no `localhost`; el puerto cambia cada vez que se genera un código). Después `adb connect IP:PUERTO_PRINCIPAL` (el de la pantalla principal) y `adb devices` tiene que mostrar `device`.
4. Activar el *wakelock* de Termux desde su notificación (necesita permiso de notificaciones).

Limitación: medir desde el mismo celu agrega un poco de ruido. Sirve para saber si las intervenciones funcionan; las mediciones finas conviene repetirlas desde una PC.

## Flujo recomendado (sin depender de `sleep`)

El laboratorio espera solo a que abras el juego y te da unos segundos para llegar a la escena:

```
python3 lab/ft_lab.py --yes measure PAQUETE --seconds 40 --wait-game 120 --settle 30 --label baseline
```

Comparación repetida e intercalada (reinicia el juego solo; en cada vuelta tenés `--warmup` segundos para llegar a la escena):

```
python3 lab/ft_lab.py --yes restart-test PAQUETE --config fps=30 --config downscale=0.7 \
    --auto-restart --launch-wait 60 --warmup 40 --seconds 40 --repeat 3 --cooldown 60
python3 lab/ft_lab.py report
```

El `report` ahora muestra la variación entre repeticiones (`sd`) y un `veredicto` por config: `ruido`, `mejora`, `empeora` o `repetir` (faltan repeticiones). Las mediciones vacías (sin el juego en pantalla) ya no se guardan en `runs.csv`.

Sobre las columnas: `tirones%` mide irregularidad (frames más lentos que el doble de la mediana), no FPS bajos; un juego parejo a 28 FPS puede tener pocos tirones.
