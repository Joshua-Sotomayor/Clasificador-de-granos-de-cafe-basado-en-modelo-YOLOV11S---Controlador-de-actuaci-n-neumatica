# Sistema Clasificador Optico de Cafe Oro MOPPI

Sistema mecatronico de clasificacion en tiempo real para cafe verde (Finca Alvizua, ULSA Leon) basado en vision artificial en el borde (Edge AI), fusion de doble camara y actuacion electroneumatica determinista.

---

## Estructura del Repositorio

```text
transformaciones_granos/
├── core/                   # Deteccion YOLO, seguimiento, cinematica, fusion OR y metricas
├── ui/                     # Interfaz HMI en CustomTkinter desacoplada a 30 FPS
├── hardware/               # Puente serial Raspberry Pi 5 <-> ESP32 y control de banda/valvulas
├── storage/                # Persistencia offline-first (SQLite WAL + sincronizacion MongoDB)
├── vision/                 # Modulos auxiliares de preprocesamiento y vision espacial
├── ESP32-Esclavo-MOPI/     # Firmware PlatformIO/C++ para el controlador esclavo ESP32
├── models/                 # Pesos entrenados YOLO11s (best.pt tri-clase y best_13clases.pt)
├── tests/                  # Suite de pruebas unitarias y de integracion
├── entrenamiento/          # Scripts de dataset/aumento, graficos y datasets YOLO
├── legacy/                 # Interfaces previas (Flet/CTk), scripts y documentos historicos
├── main_dashboard.py       # Punto de entrada principal del sistema HMI y clasificacion
├── requirements.txt        # Dependencias Python del sistema
└── .env.example            # Plantilla de variables de entorno (copiar a .env)
```

---

## Arquitectura Maestro-Esclavo

El procesamiento y control se dividen entre una unidad maestra de computo y un controlador esclavo en tiempo real:

- **Maestro (`Raspberry Pi 5` + acelerador `Hailo-8L`):** ejecuta la inferencia de doble camara (superior e inferior) con modelos compartidos (`models/best.pt` de 3 clases o `models/best_13clases.pt` de 13 clases), consolida las detecciones, calcula los tiempos de disparo cinematico y gestiona la interfaz HMI y la persistencia SQLite/MongoDB.
- **Esclavo (`ESP32` en placa `-PCB1`, UART a `115200` baudios):** ejecuta la actuacion determinista sin bloqueo con temporizacion `millis()`:
  - **4 electrovalvulas neumaticas:** `GPIO 25, 26, 27, 14` con pulso fijo de `20 ms`.
  - **Alimentador vibratorio (`0 a 5 V`):** senal PWM de `20 kHz` a 8 bits en `GPIO 22`, gobernada por comandos seriales `BANDA:100`, `BANDA:50` y `BANDA:0`.
  - **4 sensores piezoresistivos (`-SP0` a `-SP3`):** entradas analogicas en `GPIO 34, 35, 32, 33`.
  - **4 luces piloto (`-H1` a `-H4`):** salidas indicadoras en `GPIO 18, 17, 16, 4`.

---

## Cinematica, Doble Camara y Rendimiento

- **Cinematica de caida libre:** los granos descienden por una rampa de `0.480 m` inclinada a `60°`, alcanzando una velocidad de salida entre `~2.5` y `2.61 m/s` (`BELT_SPEED_M_S=2.61`). En la zona de inspeccion y eyeccion (`Y_NOZZLE_PX=530`), la distancia de caida es `d_caida = 35.3 mm` con un tiempo de vuelo `t_vuelo = 13.5 ms` y compensacion electromecanica de valvula (`VALVE_RESPONSE_TIME_MS=3.0`).
- **Fusion OR de doble camara:** ambas camaras comparten el mismo modelo neuronal. La camara superior asigna carril virtual (`0..3`) y linea de disparo; la camara inferior inspecciona el reverso y consolida la orden mediante logica OR. La orientacion de la camara inferior se configura con `MOPI_VOLTEO_INFERIOR`:
  - `logico` (valor por defecto): invierte coordenadas X y numero de canal en la fusion OR sin voltear la imagen.
  - `imagen`: aplica `cv2.flip` horizontal sobre el cuadro sin invertir coordenadas.
- **Preprocesamiento CLAHE (`MOPI_USAR_CLAHE`):** esta apagado por defecto (`0`) para preservar la respuesta cromatica natural del grano y evitar latencia adicional; puede activarse con `1` junto con `MOPI_CLAHE_CLIP_LIMIT` y `MOPI_CLAHE_TILE_GRID`.
- **Desacoplamiento inferencia/HMI:** los hilos de captura e inferencia operan de forma independiente al refresco visual de la interfaz CustomTkinter, limitado a `30 FPS` para mantener fluida la HMI sin frenar el pipeline de deteccion. `MOPI_FPS_LIMITE=0` deja la inferencia sin tope artificial (un entero positivo fija un limite para pruebas en CPU).

---

## Configuracion Inicial (Para Evaluacion y Jurado)

Antes de iniciar la aplicacion por primera vez, debe crear el archivo de configuracion local `.env` a partir de la plantilla `.env.example` quitando el sufijo `.example`:

- **Linux / macOS / Raspberry Pi OS:**
  ```bash
  cp .env.example .env
  ```
- **Windows (PowerShell):**
  ```powershell
  Copy-Item .env.example .env
  ```

Abra el archivo `.env` recien creado y complete sus credenciales y parametros locales:

1. **`MONGO_URI`:** coloque la cadena de conexion de MongoDB Atlas (o dejela vacia si evaluara unicamente con respaldo local SQLite en `storage/respaldo_local.db`).
2. **`SERIAL_PORT` y `SERIAL_SIMULATION_MODE`:** ajuste el puerto serial del ESP32 (`COM3` en Windows o `/dev/ttyUSB0` / `/dev/ttyACM0` en Linux/Raspberry Pi), o active `SERIAL_SIMULATION_MODE=True` si ejecuta sin placa fisica conectada.
3. **`CAMERA_SOURCE_TOP` y `CAMERA_SOURCE_BOTTOM`:** configure los indices de camara o rutas de video de prueba.

---

## Instalacion, Ejecucion y Pruebas

### 1. Requisitos e Instalacion

Requiere Python 3.10 o superior:

```bash
pip install -r requirements.txt
```

### 2. Ejecucion del Sistema

```bash
python main_dashboard.py
```

### 3. Ejecucion de Pruebas

Con `pytest`:

```bash
pytest tests -v
```

O mediante el ejecutor integrado de la suite:

```bash
python tests/run_all_tests.py
```

#### Composicion de la Suite de Pruebas (`98` pruebas en `14` archivos)

Al ejecutar `pytest tests -v`, se validan de forma integrada dos grupos de pruebas sobre los mismos `14` modulos de prueba para asegurar que no existan regresiones sobre la linea base documentada:

- **Linea base documentada en la tesis (`85` pruebas en `14` modulos):** constituye la suite oficial reportada en la seccion de Resultados y Discusion del documento de investigacion (`100 %` de aprobacion y `77.96 %` de cobertura).
- **Pruebas complementarias de regresion (`+13` pruebas, total `98`):** casos adicionales incorporados tras los ajustes de mantenimiento y endurecimiento de codigo (CLAHE configurable apagado por defecto, volteo de camara secundaria sin doble inversion, desacoplamiento de FPS por evento, homologacion cinematica a `2.61 m/s` y eliminacion del fallback automatico a simulacion cuando no hay camara fisica).
