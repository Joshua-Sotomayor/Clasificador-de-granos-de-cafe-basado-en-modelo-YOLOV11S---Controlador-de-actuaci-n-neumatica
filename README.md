# Sistema Clasificador Óptico de Café Oro MOPPI

Sistema mecatrónico de clasificación en tiempo real para café verde (Finca Alvizua, ULSA León) basado en visión artificial en el borde (Edge AI), fusión de doble cámara y actuación electroneumática determinista.

---

## Estructura del Repositorio

```text
transformaciones_granos/
├── core/                   # Detección YOLO, seguimiento, cinemática, fusión OR y métricas
├── ui/                     # Interfaz HMI en CustomTkinter desacoplada a 30 FPS
├── hardware/               # Puente serial Raspberry Pi 5 <-> ESP32 y control de banda/válvulas
├── storage/                # Persistencia offline-first (SQLite WAL + sincronización MongoDB)
├── vision/                 # Módulos auxiliares de preprocesamiento y visión espacial
├── ESP32-Esclavo-MOPI/     # Firmware PlatformIO/C++ para el controlador esclavo ESP32
├── models/                 # Pesos entrenados YOLO11s (best.pt tri-clase y best_13clases.pt)
├── tests/                  # Suite de pruebas unitarias y de integración
├── entrenamiento/          # Scripts de dataset/aumento, gráficos y datasets YOLO
├── legacy/                 # Interfaces previas (Flet/CTk), scripts y documentos históricos
├── main_dashboard.py       # Punto de entrada principal del sistema HMI y clasificación
├── requirements.txt        # Dependencias Python del sistema
└── .env.example            # Plantilla de variables de entorno (copiar a .env)
```

---

## Arquitectura Maestro-Esclavo

El procesamiento y control se dividen entre una unidad maestra de cómputo y un controlador esclavo en tiempo real:

- **Maestro (`Raspberry Pi 5` + acelerador `Hailo-8L`):** ejecuta la inferencia de doble cámara (superior e inferior) con modelos compartidos (`models/best.pt` de 3 clases o `models/best_13clases.pt` de 13 clases), consolida las detecciones, calcula los tiempos de disparo cinemático y gestiona la interfaz HMI y la persistencia SQLite/MongoDB.
- **Esclavo (`ESP32` en placa `-PCB1`, UART a `115200` baudios):** ejecuta la actuación determinista sin bloqueo con temporización `millis()`:
  - **4 electroválvulas neumáticas:** `GPIO 25, 26, 27, 14` con pulso fijo de `20 ms`.
  - **Alimentador vibratorio (`0 a 5 V`):** señal PWM de `20 kHz` a 8 bits en `GPIO 22`, gobernada por comandos seriales `BANDA:100`, `BANDA:50` y `BANDA:0`.
  - **4 sensores piezoresistivos (`-SP0` a `-SP3`):** entradas analógicas en `GPIO 34, 35, 32, 33`.
  - **4 luces piloto (`-H1` a `-H4`):** salidas indicadoras en `GPIO 18, 17, 16, 4`.

---

## Cinemática, Doble Cámara y Rendimiento

- **Cinemática de caída libre:** los granos descienden por una rampa de `0.480 m` inclinada a `60°`, alcanzando una velocidad de salida entre `~2.5` y `2.61 m/s` (`BELT_SPEED_M_S=2.61`). En la zona de inspección y eyección (`Y_NOZZLE_PX=530`), la distancia de caída es `d_caida = 35.3 mm` con un tiempo de vuelo `t_vuelo = 13.5 ms` y compensación electromecánica de válvula (`VALVE_RESPONSE_TIME_MS=3.0`).
- **Fusión OR de doble cámara:** ambas cámaras comparten el mismo modelo neuronal. La cámara superior asigna carril virtual (`0..3`) y línea de disparo; la cámara inferior inspecciona el reverso y consolida la orden mediante lógica OR. La orientación de la cámara inferior se configura con `MOPI_VOLTEO_INFERIOR`:
  - `logico` (valor por defecto): invierte coordenadas X y número de canal en la fusión OR sin voltear la imagen.
  - `imagen`: aplica `cv2.flip` horizontal sobre el cuadro sin invertir coordenadas.
- **Preprocesamiento CLAHE (`MOPI_USAR_CLAHE`):** está apagado por defecto (`0`) para preservar la respuesta cromática natural del grano y evitar latencia adicional; puede activarse con `1` junto con `MOPI_CLAHE_CLIP_LIMIT` y `MOPI_CLAHE_TILE_GRID`.
- **Desacoplamiento inferencia/HMI:** los hilos de captura e inferencia operan de forma independiente al refresco visual de la interfaz CustomTkinter, limitado a `30 FPS` para mantener fluida la HMI sin frenar el pipeline de detección. `MOPI_FPS_LIMITE=0` deja la inferencia sin tope artificial (un entero positivo fija un límite para pruebas en CPU).

---

## Configuración Inicial (Para Evaluación y Jurado)

Antes de iniciar la aplicación por primera vez, debe crear el archivo de configuración local `.env` a partir de la plantilla `.env.example` quitando el sufijo `.example`:

- **Linux / macOS / Raspberry Pi OS:**
  ```bash
  cp .env.example .env
  ```
- **Windows (PowerShell):**
  ```powershell
  Copy-Item .env.example .env
  ```

Abra el archivo `.env` recién creado y complete sus credenciales y parámetros locales:

1. **`MONGO_URI`:** coloque la cadena de conexión de MongoDB Atlas (o déjela vacía si evaluará únicamente con respaldo local SQLite en `storage/respaldo_local.db`).
2. **`SERIAL_PORT` y `SERIAL_SIMULATION_MODE`:** ajuste el puerto serial del ESP32 (`COM3` en Windows o `/dev/ttyUSB0` / `/dev/ttyACM0` en Linux/Raspberry Pi), o active `SERIAL_SIMULATION_MODE=True` si ejecuta sin placa física conectada.
3. **`CAMERA_SOURCE_TOP` y `CAMERA_SOURCE_BOTTOM`:** configure los índices de cámara o rutas de video de prueba.

---

## Instalación, Ejecución y Pruebas

### 1. Requisitos e Instalación

Requiere Python 3.10 o superior:

```bash
pip install -r requirements.txt
```

### 2. Ejecución del Sistema

```bash
python main_dashboard.py
```

### 3. Ejecución de Pruebas

Con `pytest`:

```bash
pytest tests -v
```

O mediante el ejecutor integrado de la suite:

```bash
python tests/run_all_tests.py
```

#### Composición de la Suite de Pruebas (`98` pruebas en `14` archivos)

Al ejecutar `pytest tests -v`, se validan de forma integrada dos grupos de pruebas sobre los mismos `14` módulos de prueba para asegurar que no existan regresiones sobre la línea base documentada:

- **Línea base documentada en la tesis (`85` pruebas en `14` módulos):** constituye la suite oficial reportada en la sección de Resultados y Discusión del documento de investigación (`100 %` de aprobación y `77.96 %` de cobertura).
- **Pruebas complementarias de regresión (`+13` pruebas, total `98`):** casos adicionales incorporados tras los ajustes de mantenimiento y endurecimiento de código (CLAHE configurable apagado por defecto, volteo de cámara secundaria sin doble inversión, desacoplamiento de FPS por evento, homologación cinemática a `2.61 m/s` y eliminación del fallback automático a simulación cuando no hay cámara física).

---

## Créditos Institucionales

**Proyecto de Investigación (`MOPI 37-2026`):** *Modelado de un sistema electromecánico de clasificación de café oro asistido por visión artificial que garantice la calidad productiva de la Finca Alvizua, Matagalpa-Nicaragua.*

- **Institución:** Universidad Tecnológica La Salle (ULSA León), carrera de Ingeniería en Mecatrónica y Sistemas de Control.
- **Autores:** Marlon Enrique Alvizua Pravia, José Antonio Hernández Moreno, Kevin Alexander Ortiz Orozco y Joshua Amaru Sotomayor.
- **Tutor:** MSc. Ismael Antonio Sánchez Roque.
