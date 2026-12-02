"""
Capa de Detección en Tiempo Real (Productor Asíncrono Desacoplado)
Arquitectura de Doble Cámara Maestro-Esclavo y Doble Hilo:
1. Hilo de Captura: Adquiere frames sincronizados (Cámara Superior / Dorsal y Cámara Inferior / Ventral)
   a 30 FPS continuos con visualización dual y renderizado espacial sin congelamiento.
2. Hilo de Inferencia: Ejecuta YOLOv8/v11 en paralelo y realiza la fusión lógica booleana
   OR inclusivo entre caras dorsal y ventral.
3. Seguidor de Granos Anti-Duplicidad: Asegura que cada defecto dispare su electroválvula
   exactamente una sola vez al cruzar la línea de disparo (Y >= 500).
"""

import os
import math
import cv2
import base64
import time
import threading
import queue
import numpy as np
from typing import Dict, Any, List, Optional, Union, Tuple, Callable


# =====================================================================
# HELPERS DE LECTURA SEGURA DE VARIABLES DE ENTORNO
# =====================================================================
def _leer_bool_env(nombre: str, default: bool) -> bool:
    """Lee una variable de entorno booleana con respaldo seguro al valor por defecto."""
    raw = os.getenv(nombre)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "si"):
        return True
    if val in ("0", "false", "no"):
        return False
    return default


def _leer_float_env(nombre: str, default: float) -> float:
    """Lee una variable de entorno flotante con parseo seguro y respaldo al valor por defecto."""
    raw = os.getenv(nombre)
    if raw is None or not raw.strip():
        return float(default)
    try:
        valor = float(raw.strip())
        if math.isnan(valor) or math.isinf(valor):
            return float(default)
        return valor
    except (ValueError, TypeError):
        return float(default)


def _leer_tile_grid_env(nombre: str, default: Tuple[int, int] = (8, 8)) -> Tuple[int, int]:
    """
    Lee el tamano de grilla CLAHE desde variable de entorno.
    Acepta formatos '8,8', '8x8' o '8', validando enteros >= 1 con respaldo seguro.
    """
    raw = os.getenv(nombre)
    if raw is None:
        return default
    val = raw.strip().lower()
    if not val:
        return default
    try:
        if "," in val:
            partes = [p.strip() for p in val.split(",")]
            if len(partes) != 2:
                return default
            w, h = int(partes[0]), int(partes[1])
        elif "x" in val:
            partes = [p.strip() for p in val.split("x")]
            if len(partes) != 2:
                return default
            w, h = int(partes[0]), int(partes[1])
        else:
            n = int(val)
            w, h = n, n
        if w >= 1 and h >= 1:
            return (w, h)
    except (ValueError, TypeError):
        pass
    return default


def _leer_modo_volteo_inferior_env(default: str = "logico") -> str:
    """
    Lee el modo de volteo para la camara inferior ('logico' o 'imagen', case-insensitive).
    Retorna 'logico' ante valores desconocidos.
    """
    default_norm = default.strip().lower() if isinstance(default, str) else "logico"
    if default_norm not in ("logico", "imagen"):
        default_norm = "logico"
    raw = os.getenv("MOPI_VOLTEO_INFERIOR")
    if raw is None:
        return default_norm
    val = raw.strip().lower()
    if val in ("logico", "imagen"):
        return val
    return "logico"


def _es_fuente_demo(fuente: Any) -> bool:
    """Retorna True unicamente cuando la fuente fue configurada de forma explicita como demo."""
    return str(fuente).strip().lower() in ("demo", "simulado", "synthetic")


# =====================================================================
# CONSTANTES DE MAPEO ESPACIAL, DOBLE CÁMARA Y ACTUACIÓN MECATRÓNICA
# =====================================================================
ANCHO_BANDA_PX: int = 640
ALTO_FRAME_PX: int = 640
NUM_CANALES_VIRTUALES: int = 4
ANCHO_CANAL_PX: int = 160        # 640 / 4 = 160 px para las 5 líneas divisorias de canales
NUM_CARRILES_ACTUACION: int = 4  # 4 carriles virtuales para la neumática
ANCHO_CARRIL_PX: int = 160       # canal = int(x_center // 160)
LINEA_DISPARO_Y: int = 500       # Y = 500 coordenada de activación para válvulas ESP32

# Homologacion cinematica (rampa de 0.480 m a 60 grados: 2.0-3.0 m/s, ~2.5 m/s DEM)
BELT_SPEED_M_S_DEFAULT: float = float(os.getenv("BELT_SPEED_M_S", "2.61"))
PIXELS_PER_METER_Y_DEFAULT: float = float(os.getenv("PIXELS_PER_METER_Y", "6400"))
Y_NOZZLE_PX_DEFAULT: int = int(os.getenv("Y_NOZZLE_PX", "530"))
VALVE_RESPONSE_TIME_MS_DEFAULT: float = float(os.getenv("VALVE_RESPONSE_TIME_MS", "3.0"))
RUTA_CONFIG_MAQUINA_DEFAULT: str = os.path.join(os.path.dirname(__file__), "..", "storage", "config_maquina.json")

# Normalizacion CLAHE configurable (apagada por defecto para preservar velocidad)
MOPI_USAR_CLAHE_DEFAULT: bool = _leer_bool_env("MOPI_USAR_CLAHE", False)
MOPI_CLAHE_CLIP_LIMIT_DEFAULT: float = _leer_float_env("MOPI_CLAHE_CLIP_LIMIT", 2.0)
MOPI_CLAHE_TILE_GRID_DEFAULT: Tuple[int, int] = _leer_tile_grid_env("MOPI_CLAHE_TILE_GRID", (8, 8))

# Modo de volteo horizontal de camara secundaria sin doble inversion:
# - "logico" (por defecto, menor costo computacional): invierte coordenadas x_inv = ancho - x
#   y canal_inv = 3 - canal en la fusion OR, sin copiar ni voltear el tensor de imagen.
# - "imagen": aplica cv2.flip(frame, 1) sobre el fotograma inferior y desactiva la inversion
#   de coordenadas en la fusion OR para garantizar matematicamente cero doble inversion.
MOPI_VOLTEO_INFERIOR_DEFAULT: str = _leer_modo_volteo_inferior_env("logico")

# Limite opcional de FPS para el hilo de inferencia (0.0 = sin techo rigido)
MOPI_FPS_LIMITE_DEFAULT: float = _leer_float_env("MOPI_FPS_LIMITE", 0.0)


def calcular_desplazamiento_cinematico(
    valvula_latencia_ms: float,
    serial_latencia_ms: float = 0.0,
    inferencia_latencia_ms: float = 0.0,
    belt_speed_m_s: float = BELT_SPEED_M_S_DEFAULT,
    pixels_per_meter_y: float = PIXELS_PER_METER_Y_DEFAULT,
    y_nozzle_px: int = Y_NOZZLE_PX_DEFAULT,
) -> Tuple[float, int]:
    """
    Cálculo de Desplazamiento Predictivo y Coordenada de Disparo:
    t_total_s = (t_valvula_ms + t_serial_ms + t_inferencia_ms) / 1000
    delta_y_offset = v_banda * t_total_s * PPM_y
    y_trigger = y_nozzle - delta_y_offset
    """
    t_total_s = (float(valvula_latencia_ms) + float(serial_latencia_ms) + float(inferencia_latencia_ms)) / 1000.0
    delta_y_offset = belt_speed_m_s * t_total_s * pixels_per_meter_y
    y_trigger = int(round(y_nozzle_px - delta_y_offset))
    return delta_y_offset, y_trigger

CAMERA_MATCHING_X_TOLERANCE_PX_DEFAULT: int = int(os.getenv("CAMERA_MATCHING_X_TOLERANCE_PX", "25"))
CAMERA_SOURCE_TOP_DEFAULT: Union[int, str] = os.getenv("CAMERA_SOURCE_TOP", "0")
CAMERA_SOURCE_BOTTOM_DEFAULT: Union[int, str] = os.getenv("CAMERA_SOURCE_BOTTOM", "1")


def calcular_centroide(caja: Union[tuple, list]) -> Tuple[int, int]:
    """
    Extrae las coordenadas de la caja delimitadora (Bounding Box: x1, y1, x2, y2)
    y calcula el centroide espacial (x_center, y_center).
    """
    x1, y1, x2, y2 = caja
    x_center = int(round((x1 + x2) / 2.0))
    y_center = int(round((y1 + y2) / 2.0))
    return x_center, y_center


def asignar_canal(
    x_center: Union[int, float],
    ancho_carril: int = ANCHO_CARRIL_PX,
    total_canales: int = NUM_CARRILES_ACTUACION,
) -> int:
    """
    Determina a qué canal o carril virtual [0 a 3] pertenece el grano mediante una división entera:
    canal = int(x_center // 160)
    Canal 0: [0 a 160 px]
    Canal 1: [160 a 320 px]
    Canal 2: [320 a 480 px]
    Canal 3: [480 a 640 px]
    Acota el valor en el rango seguro [0, total_canales - 1].
    """
    canal = int(x_center // ancho_carril)
    return max(0, min(canal, total_canales - 1))


def aplicar_normalizacion_clahe(
    frame: np.ndarray,
    clip_limit: float = 2.0,
    tile_grid_size: Tuple[int, int] = (8, 8),
) -> np.ndarray:
    """
    Normaliza la iluminación del fotograma BGR mediante ecualización adaptativa CLAHE
    en el canal de luminancia (L) del espacio de color LAB, estabilizando la inferencia
    ante fluctuaciones de exposición automática de la cámara.
    """
    if frame is None or not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3:
        return frame
    try:
        lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
        l_ch, a_ch, b_ch = cv2.split(lab)
        clahe = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=tile_grid_size)
        l_eq = clahe.apply(l_ch)
        lab_eq = cv2.merge((l_eq, a_ch, b_ch))
        return cv2.cvtColor(lab_eq, cv2.COLOR_LAB2BGR)
    except Exception:
        return frame


def fusionar_detecciones_doble_camara(
    detecciones_top: List[Dict[str, Any]],
    detecciones_bottom: List[Dict[str, Any]],
    tolerancia_x_px: int = CAMERA_MATCHING_X_TOLERANCE_PX_DEFAULT,
    tolerancia_y_px: int = 80,
    invertir_x_bottom: bool = False,
    ancho_frame_px: int = ANCHO_BANDA_PX,
) -> List[Dict[str, Any]]:
    """
    Fusión Lógica Booleana OR Inclusivo para Doble Cámara Maestro-Esclavo.

    Regla de Decisión:
    Eyección(grano_i) = (Clase_Top == Grano_Defecto) OR (Clase_Bottom == Grano_Defecto)

    - Cámara Superior (Maestro): Dicta canal cinemático y posición de referencia X/Y.
    - Cámara Inferior (Esclavo): Inspecciona cara ventral (reverso/hendidura).
      Si coincide en el mismo canal y |X_top - X_bottom| <= tolerancia_x_px
      (y |Y_top - Y_bottom| <= tolerancia_y_px cuando hay coordenada Y disponible),
      transfiere su diagnóstico de anomalía al grano maestro correspondiente.
    - La cámara inferior NUNCA calcula línea de disparo ni emite órdenes a ESP32.
    - Si invertir_x_bottom=True (modo "logico"), invierte x_bot = ancho_frame_px - x_raw
      y canal_bot = (NUM_CARRILES_ACTUACION - 1) - canal_raw solo para el emparejamiento,
      evitando copiar o voltear el tensor de imagen. Con invertir_x_bottom=False
      (por defecto, o modo "imagen" tras cv2.flip), compara coordenadas directas.

    :param detecciones_top: Detecciones de cara dorsal (Maestro).
    :param detecciones_bottom: Detecciones de cara ventral (Esclavo).
    :param tolerancia_x_px: Ventana de tolerancia horizontal en píxeles.
    :param tolerancia_y_px: Ventana de tolerancia vertical en píxeles.
    :param invertir_x_bottom: Invierte X y canal de detecciones inferiores en fusion logica.
    :param ancho_frame_px: Ancho del fotograma inferior en pixeles para la inversion logica.
    :return: Lista de detecciones maestras consolidadas con diagnóstico fusionado.
    """
    bottom_disponibles = list(detecciones_bottom)

    for grano_top in detecciones_top:
        canal_top = grano_top.get("canal", asignar_canal(grano_top.get("x_center", 0)))
        x_top = grano_top.get("x_center", 0)
        tiene_y_top = "y_center" in grano_top
        y_top = grano_top.get("y_center", 0)

        mejor_idx_bottom = None
        menor_distancia = float("inf")

        for idx, grano_bot in enumerate(bottom_disponibles):
            x_raw = grano_bot.get("x_center", 0)
            if invertir_x_bottom:
                x_bot = ancho_frame_px - x_raw
                canal_raw = grano_bot.get("canal", asignar_canal(x_raw))
                canal_bot = max(0, min((NUM_CARRILES_ACTUACION - 1) - canal_raw, NUM_CARRILES_ACTUACION - 1))
            else:
                x_bot = x_raw
                canal_bot = grano_bot.get("canal", asignar_canal(x_raw))

            if canal_bot != canal_top:
                continue

            delta_x = abs(x_bot - x_top)
            if delta_x > tolerancia_x_px:
                continue

            if tiene_y_top and "y_center" in grano_bot:
                delta_y = abs(grano_bot.get("y_center", 0) - y_top)
                if delta_y > tolerancia_y_px:
                    continue
                dist_match = (delta_x ** 2 + delta_y ** 2) ** 0.5
            else:
                dist_match = float(delta_x)

            if dist_match < menor_distancia:
                menor_distancia = dist_match
                mejor_idx_bottom = idx

        def_top = bool(grano_top.get("es_defecto", False))

        if mejor_idx_bottom is not None:
            grano_match = bottom_disponibles.pop(mejor_idx_bottom)
            def_bot = bool(grano_match.get("es_defecto", False))

            # Fusión booleana OR inclusivo
            es_defecto_fused = def_top or def_bot

            grano_top["es_defecto"] = es_defecto_fused
            grano_top["defecto_confirmado"] = es_defecto_fused
            grano_top["match_bottom"] = True
            grano_top["deteccion_bottom"] = grano_match
            if def_top and def_bot:
                grano_top["origen_defecto"] = "AMBOS"
            elif def_top:
                grano_top["origen_defecto"] = "TOP"
            elif def_bot:
                grano_top["origen_defecto"] = "BOTTOM"
            else:
                grano_top["origen_defecto"] = "NINGUNO"

            grano_match["pareado_con_top"] = True
            grano_match["defecto_confirmado"] = es_defecto_fused
        else:
            grano_top["es_defecto"] = def_top
            grano_top["defecto_confirmado"] = def_top
            grano_top["match_bottom"] = False
            grano_top["origen_defecto"] = "TOP" if def_top else "NINGUNO"

    for rem in bottom_disponibles:
        rem["pareado_con_top"] = False

    return detecciones_top


class GranoRastreado:
    """Representa el estado cinemático y de actuación de un grano individual en la banda."""

    def __init__(self, id_grano: int, x: int, y: int, canal: int, es_defecto: bool):
        self.id: int = id_grano
        self.x: int = x
        self.y: int = y
        self.canal: int = canal
        self.es_defecto: bool = es_defecto
        self.procesado: bool = False
        self.primer_visto: float = time.time()
        self.ultimo_visto: float = time.time()
        self.frames_visto: int = 1


class SeguidorGranos:
    """
    Seguidor espacial anti-duplicidad para actuación mecatrónica (ESP32) y conteo de lotes.
    Rastrea el tránsito cinemático de los granos a lo largo de cuadros sucesivos
    mediante emparejamiento global por mínima distancia euclidiana y garantiza que cada
    grano defectuoso active su electroválvula EXACTAMENTE UNA VEZ al cruzar la línea de disparo.
    """

    def __init__(
        self,
        distancia_max_px: float = 65.0,
        tiempo_vida_s: float = 5.0,
    ):
        self.distancia_max_px = distancia_max_px
        self.tiempo_vida_s = tiempo_vida_s
        self._siguiente_id: int = 1
        self.granos_activos: Dict[int, GranoRastreado] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        """Reinicia el historial de rastreo y contadores de identificación."""
        with self._lock:
            self.granos_activos.clear()
            self._siguiente_id = 1

    def actualizar_y_filtrar_disparos(
        self,
        detecciones: List[Dict[str, Any]],
        linea_disparo_y: int = LINEA_DISPARO_Y,
    ) -> List[int]:
        """
        Asocia detecciones del frame actual con granos rastreados mediante mínima
        distancia euclidiana global (evitando el robo de IDs entre granos vecinos)
        y filtra disparos redundantes.

        :param detecciones: Lista de diccionarios de detecciones con centroides y canal.
        :param linea_disparo_y: Umbral horizontal Y donde se activa la eyección mecatrónica.
        :return: Lista de canales [0..3] que deben disparar pulso en este ciclo.
        """
        with self._lock:
            ahora = time.time()
            canales_a_disparar: List[int] = []

            # 1. Calcular todas las distancias candidatas (distancia, id_grano, idx_det)
            pares_candidatos = []
            for idx_det, det in enumerate(detecciones):
                cx = det.get("x_center", 0)
                cy = det.get("y_center", 0)
                for gid, grano in self.granos_activos.items():
                    dist = ((cx - grano.x) ** 2 + (cy - grano.y) ** 2) ** 0.5
                    if dist < self.distancia_max_px:
                        pares_candidatos.append((dist, gid, idx_det))

            # 2. Ordenar globalmente de menor a mayor distancia para asignación biunívoca óptima
            pares_candidatos.sort(key=lambda item: item[0])

            granos_asociados = set()
            dets_asociadas: Dict[int, int] = {}
            for _, gid, idx_det in pares_candidatos:
                if gid in granos_asociados or idx_det in dets_asociadas:
                    continue
                granos_asociados.add(gid)
                dets_asociadas[idx_det] = gid

            # 3. Actualizar granos emparejados y registrar nuevos granos
            for idx_det, det in enumerate(detecciones):
                cx = det.get("x_center", 0)
                cy = det.get("y_center", 0)
                canal = det.get("canal", asignar_canal(cx))
                es_def = bool(det.get("es_defecto", False))

                mejor_id = dets_asociadas.get(idx_det)

                if mejor_id is not None:
                    grano = self.granos_activos[mejor_id]
                    grano.x = cx
                    grano.y = cy
                    grano.canal = canal
                    grano.es_defecto = es_def
                    grano.ultimo_visto = ahora
                    grano.frames_visto += 1

                    det["id_seguimiento"] = grano.id
                    det["procesado"] = grano.procesado
                    det["es_nuevo"] = False

                    # Disparo único al cruzar línea cinemática
                    if grano.es_defecto and grano.y >= linea_disparo_y and not grano.procesado:
                        grano.procesado = True
                        det["procesado"] = True
                        canales_a_disparar.append(grano.canal)
                else:
                    # Nuevo grano ingresado al campo de visión
                    nuevo_id = self._siguiente_id
                    self._siguiente_id += 1

                    nuevo_grano = GranoRastreado(
                        id_grano=nuevo_id,
                        x=cx,
                        y=cy,
                        canal=canal,
                        es_defecto=es_def,
                    )
                    det["id_seguimiento"] = nuevo_id
                    det["es_nuevo"] = True

                    # Si el grano nace ya sobre o después de la línea de disparo
                    if es_def and cy >= linea_disparo_y:
                        nuevo_grano.procesado = True
                        det["procesado"] = True
                        canales_a_disparar.append(canal)
                    else:
                        det["procesado"] = False

                    self.granos_activos[nuevo_id] = nuevo_grano
                    granos_asociados.add(nuevo_id)

            # Purgar de memoria granos que salieron de la banda
            ids_expirados = [
                gid for gid, g in self.granos_activos.items()
                if (ahora - g.ultimo_visto) > self.tiempo_vida_s
            ]
            for gid in ids_expirados:
                del self.granos_activos[gid]

            return canales_a_disparar


class YOLODetector:
    """
    Productor multihilo de detección de granos de café con soporte de doble cámara maestro-esclavo.
    Separa la captura sincronizada de video de la inferencia de red neuronal para fluidez total (30-60 FPS).
    """

    # Colores BGR institucionales para visualización OpenCV
    COLOR_SANO_BGR = (48, 123, 25)       # Verde ULSA (#197B30)
    COLOR_DEFECTO_BGR = (34, 50, 200)    # Rojo/Cálido para defectos
    COLOR_TEXTO_FONDO = (50, 59, 74)     # Café oscuro

    NOMBRES_CLASES_DEFECTO = {
        0: "Arabica_Agrio",
        1: "Arabica_Brocado",
        2: "Arabica_Bueno",
        3: "Arabica_Cereza",
        4: "Arabica_Concha",
        5: "Arabica_Inmaduro",
        6: "Arabica_Negro",
        7: "Arabica_Quebrado",
        8: "Robusta_Brocado",
        9: "Robusta_Bueno",
        10: "Robusta_Cereza",
        11: "Robusta_Negro",
        12: "Robusta_Quebrado",
    }

    # Taxonomía del modelo campeón Tri-Clase (V10)
    NOMBRES_CLASES_TRICLASE = {
        0: "Arabica_Bueno",
        1: "Robusta_Bueno",
        2: "Grano_Defecto",
    }

    def __init__(
        self,
        ruta_modelo: str = "models/best.pt",
        fuente_video: Union[int, str] = 0,
        cola_salida: Optional[queue.Queue] = None,
        confianza_minima: float = 0.30,
        resolucion_captura: tuple = (640, 640),
        linea_disparo_y: int = LINEA_DISPARO_Y,
        callback_actuacion: Optional[Callable[[int, Dict[str, Any]], None]] = None,
        esp32_bridge: Optional[Any] = None,
        fuente_video_top: Optional[Union[int, str]] = None,
        fuente_video_bottom: Optional[Union[int, str]] = None,
        tolerancia_x_match: Optional[int] = None,
        ruta_modelo_13clases: Optional[str] = None,
    ):
        """
        :param ruta_modelo: Ruta al archivo de pesos Tri-clase (.pt). Por defecto models/best.pt.
        :param fuente_video: Índice de cámara primaria o 'demo'.
        :param cola_salida: Cola thread-safe donde se depositan los payloads para la UI.
        :param confianza_minima: Umbral mínimo de confianza para registrar una detección.
        :param resolucion_captura: Tupla (ancho, alto) para la captura de video (default 640x640).
        :param linea_disparo_y: Coordenada Y de la línea horizontal de disparo ESP32 (default 500).
        :param callback_actuacion: Función callback opcional invocada al disparar una válvula neumática.
        :param esp32_bridge: Instancia de ESP32Bridge para control de electroválvulas mecatrónicas.
        :param fuente_video_top: Fuente para la cámara superior (Master / Dorsal).
        :param fuente_video_bottom: Fuente para la cámara inferior (Slave / Ventral).
        :param tolerancia_x_match: Tolerancia en píxeles para el acoplamiento espacial X.
        :param ruta_modelo_13clases: Ruta al archivo de pesos de 13 clases (.pt). Por defecto models/best_13clases.pt.
        """
        self.ruta_modelo_triclase = ruta_modelo or os.getenv("MODEL_PATH", "models/best.pt")
        self.ruta_modelo_13clases = ruta_modelo_13clases or os.getenv("MODEL_13CLASES_PATH", "models/best_13clases.pt")
        self.ruta_modelo = self.ruta_modelo_triclase
        self.es_modo_13clases: bool = False
        self.modo_sahi: bool = False

        self.fuente_video = fuente_video
        self.cola_salida = cola_salida if cola_salida is not None else queue.Queue(maxsize=3)
        self.confianza_minima = confianza_minima
        self.resolucion_captura = resolucion_captura
        self.linea_disparo_y = linea_disparo_y
        self.callback_actuacion = callback_actuacion
        self.esp32_bridge = esp32_bridge

        # Configuración de Doble Cámara
        if fuente_video_top is not None:
            self.fuente_video_top = fuente_video_top
        elif _es_fuente_demo(fuente_video):
            self.fuente_video_top = "demo"
        elif fuente_video != 0 and fuente_video is not None:
            self.fuente_video_top = fuente_video
        else:
            self.fuente_video_top = CAMERA_SOURCE_TOP_DEFAULT

        if fuente_video_bottom is not None:
            self.fuente_video_bottom = fuente_video_bottom
        elif _es_fuente_demo(fuente_video):
            self.fuente_video_bottom = "demo"
        else:
            self.fuente_video_bottom = CAMERA_SOURCE_BOTTOM_DEFAULT

        self.tolerancia_x_match = (
            tolerancia_x_match if tolerancia_x_match is not None else CAMERA_MATCHING_X_TOLERANCE_PX_DEFAULT
        )

        # Seguidor espacial anti-duplicidad
        self.seguidor_granos = SeguidorGranos()

        # Cinemática de banda transportadora y actuación predictiva
        self.ruta_config_maquina = os.path.abspath(RUTA_CONFIG_MAQUINA_DEFAULT)
        self.belt_speed_m_s = _leer_float_env("BELT_SPEED_M_S", BELT_SPEED_M_S_DEFAULT)
        self.pixels_per_meter_y = PIXELS_PER_METER_Y_DEFAULT
        self.y_nozzle_px = Y_NOZZLE_PX_DEFAULT
        self.valvula_latencia_ms = VALVE_RESPONSE_TIME_MS_DEFAULT
        self.posicion_camara_invertida = False
        self.y_trigger_preview: Optional[int] = None
        self._camera_lock = threading.RLock()

        # Cargar configuración persistida o calcular por defecto
        self._cargar_config_maquina(linea_disparo_param=linea_disparo_y)

        # Estado del detector y eventos de sincronizacion sin espera activa
        self._ejecutando = False
        self._pausado = False
        self.clasificacion_activa = False
        self._solicitud_cambio_fuente: Optional[Union[int, str]] = None
        self._solicitud_cambio_fuentes: Optional[Tuple[Union[int, str], Union[int, str]]] = None
        self._lock = threading.RLock()
        self._evento_nuevo_frame = threading.Event()
        self._evento_detener = threading.Event()

        # Modelo YOLO compartido globalmente (mismo modelo para ambas cámaras)
        self.modelo = None
        self.modo_simulado = False
        self.usar_clahe: bool = _leer_bool_env("MOPI_USAR_CLAHE", False)
        self.clahe_clip_limit: float = _leer_float_env("MOPI_CLAHE_CLIP_LIMIT", 2.0)
        self.clahe_tile_grid: Tuple[int, int] = _leer_tile_grid_env("MOPI_CLAHE_TILE_GRID", (8, 8))
        # Modos soportados para MOPI_VOLTEO_INFERIOR:
        # - "logico": invierte X y canal en la fusion OR sin voltear ni copiar el frame.
        # - "imagen": aplica cv2.flip(frame, 1) una sola vez y desactiva inversion en fusion.
        self.modo_volteo_inferior: str = _leer_modo_volteo_inferior_env("logico")
        self.fps_limite_inferencia: float = _leer_float_env("MOPI_FPS_LIMITE", 0.0)
        self.imgsz_inferencia: int = 640
        self._inicializar_modelo()

        # Telemetría y estado compartido entre hilos
        self.es_dual_sincronizado = True
        self._ciclo_inferencia: int = 0
        self._frame_reciente: Optional[np.ndarray] = None
        self._frame_top_reciente: Optional[np.ndarray] = None
        self._frame_bottom_reciente: Optional[np.ndarray] = None

        self._ultimas_detecciones: List[Dict[str, Any]] = []
        self._ultimas_detecciones_top: List[Dict[str, Any]] = []
        self._ultimas_detecciones_bottom: List[Dict[str, Any]] = []

        self._latencia_inferencia_ms: float = 0.0
        self._fps_captura: float = 30.0
        self._fps_inferencia: float = 0.0
        self._hilo_captura: Optional[threading.Thread] = None
        self._hilo_inferencia: Optional[threading.Thread] = None

        # Objetos de captura OpenCV
        self._cap_top = None
        self._cap_bottom = None
        self._cap = None  # Alias para retrocompatibilidad
        self._ultimo_frame_top_real_ts: float = 0.0
        self._ultimo_frame_bottom_real_ts: float = 0.0
        self._frame_top_es_real: bool = False
        self._frame_bottom_es_real: bool = False

    @property
    def ejecutando(self) -> bool:
        """Indica si el bucle de procesamiento del detector se encuentra activo."""
        return self._ejecutando

    def _cargar_config_maquina(self, linea_disparo_param: Optional[int] = None) -> None:
        """Carga parámetros cinemáticos persistidos en storage/config_maquina.json."""
        cargado = False
        if os.path.exists(self.ruta_config_maquina):
            try:
                import json
                with open(self.ruta_config_maquina, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.valvula_latencia_ms = float(data.get("valvula_latencia_ms", self.valvula_latencia_ms))
                self.posicion_camara_invertida = bool(data.get("posicion_camara_invertida", False))
                _, y_calc = calcular_desplazamiento_cinematico(
                    self.valvula_latencia_ms,
                    belt_speed_m_s=self.belt_speed_m_s,
                    pixels_per_meter_y=self.pixels_per_meter_y,
                    y_nozzle_px=self.y_nozzle_px,
                )
                self.y_trigger = int(data.get("y_trigger_px", y_calc))
                self.linea_disparo_y = self.y_trigger
                cargado = True
            except Exception as e:
                print(f"[YOLODetector] Error leyendo config_maquina.json: {e}")

        if not cargado:
            if linea_disparo_param is not None and linea_disparo_param != LINEA_DISPARO_Y:
                self.y_trigger = linea_disparo_param
                self.linea_disparo_y = linea_disparo_param
            else:
                _, y_calc = calcular_desplazamiento_cinematico(
                    self.valvula_latencia_ms,
                    belt_speed_m_s=self.belt_speed_m_s,
                    pixels_per_meter_y=self.pixels_per_meter_y,
                    y_nozzle_px=self.y_nozzle_px,
                )
                self.y_trigger = y_calc
                self.linea_disparo_y = y_calc

    def guardar_config_maquina(self) -> None:
        """Persiste atómicamente la configuración en storage/config_maquina.json."""
        import json
        from datetime import datetime
        directorio = os.path.dirname(self.ruta_config_maquina)
        if directorio and not os.path.exists(directorio):
            os.makedirs(directorio, exist_ok=True)

        payload = {
            "valvula_latencia_ms": round(float(self.valvula_latencia_ms), 2),
            "y_trigger_px": int(self.y_trigger),
            "posicion_camara_invertida": bool(self.posicion_camara_invertida),
            "ultima_actualizacion": datetime.now().isoformat(timespec="seconds"),
        }
        ruta_tmp = f"{self.ruta_config_maquina}.tmp"
        try:
            with open(ruta_tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(ruta_tmp, self.ruta_config_maquina)
        except Exception as e:
            if os.path.exists(ruta_tmp):
                try:
                    os.remove(ruta_tmp)
                except Exception:
                    pass
            print(f"[YOLODetector] Error guardando config_maquina.json: {e}")

    def actualizar_latencia_actuador(
        self,
        nueva_latencia_ms: float,
        serial_latencia_ms: float = 0.0,
        inferencia_latencia_ms: float = 0.0,
    ) -> int:
        """
        Calcula el nuevo Y_trigger dinámicamente y lo persiste en storage/config_maquina.json.
        Actualiza self.y_trigger y self.linea_disparo_y en caliente.
        """
        with self._lock:
            self.valvula_latencia_ms = float(nueva_latencia_ms)
            _, y_trig = calcular_desplazamiento_cinematico(
                self.valvula_latencia_ms,
                serial_latencia_ms=serial_latencia_ms,
                inferencia_latencia_ms=inferencia_latencia_ms,
                belt_speed_m_s=self.belt_speed_m_s,
                pixels_per_meter_y=self.pixels_per_meter_y,
                y_nozzle_px=self.y_nozzle_px,
            )
            self.y_trigger = y_trig
            self.linea_disparo_y = y_trig
            self.y_trigger_preview = None
            self.guardar_config_maquina()
            return self.y_trigger

    def previsualizar_latencia_actuador(
        self,
        latencia_ms: float,
        serial_latencia_ms: float = 0.0,
        inferencia_latencia_ms: float = 0.0,
    ) -> int:
        """Calcula una coordenada virtual Y_trigger para previsualización discontinua en video."""
        with self._lock:
            _, y_prev = calcular_desplazamiento_cinematico(
                latencia_ms,
                serial_latencia_ms=serial_latencia_ms,
                inferencia_latencia_ms=inferencia_latencia_ms,
                belt_speed_m_s=self.belt_speed_m_s,
                pixels_per_meter_y=self.pixels_per_meter_y,
                y_nozzle_px=self.y_nozzle_px,
            )
            self.y_trigger_preview = y_prev
            return self.y_trigger_preview

    def cancelar_previsualizacion_latencia(self) -> None:
        """Descarta la previsualización y mantiene la línea operativa real."""
        with self._lock:
            self.y_trigger_preview = None

    def alternar_posicion_camaras(self) -> Tuple[Union[int, str], Union[int, str]]:
        """Invierte la asignación física de las cámaras (Top <-> Bottom) y persiste."""
        with self._lock:
            self.posicion_camara_invertida = not self.posicion_camara_invertida
            nueva_top = self.fuente_video_bottom
            nueva_bot = self.fuente_video_top
            self.cambiar_fuentes_video(nueva_top, nueva_bot)
            self.guardar_config_maquina()
            return self.fuente_video_top, self.fuente_video_bottom

    def _inicializar_modelo(self) -> None:
        """
        Carga el modelo global compartido Ultralytics YOLO (Tri-clase por defecto o 13 Clases)
        o activa modo simulado si el archivo no está presente.
        El modelo seleccionado procesa tanto la cara dorsal (superior) como la cara ventral (inferior).
        """
        ruta_actual = self.ruta_modelo_13clases if self.es_modo_13clases else self.ruta_modelo_triclase
        ruta_encontrada = None
        if ruta_actual and os.path.exists(ruta_actual):
            ruta_encontrada = ruta_actual
        elif not self.es_modo_13clases and (ruta_actual in ("best.pt", "models/best.pt", "weights/best.pt", None, "")):
            for cand in ["models/best.pt", "best.pt", "weights/best.pt"]:
                if os.path.exists(cand):
                    ruta_encontrada = cand
                    break

        try:
            from ultralytics import YOLO
            if ruta_encontrada:
                modo_txt = "13 Clases" if self.es_modo_13clases else "Tri-clase"
                print(f"[YOLODetector] Modelo global ({modo_txt}) cargado exitosamente: {ruta_encontrada}")
                self.modelo = YOLO(ruta_encontrada)
                self.ruta_modelo = ruta_encontrada
                self.modo_simulado = False
            else:
                print(f"[YOLODetector] Modelo global '{ruta_actual}' no encontrado. Operando en modo demostrativo/simulado.")
                self.modelo = None
                self.modo_simulado = True
        except ImportError:
            print("[YOLODetector] Ultralytics no disponible. Activando modo simulador sintético.")
            self.modelo = None
            self.modo_simulado = True
        except Exception as e:
            print(f"[YOLODetector] Advertencia al cargar YOLO ({e}). Usando modo simulador.")
            self.modelo = None
            self.modo_simulado = True

    def cambiar_modelo(self, usar_13_clases: bool, modo_sahi: bool = False) -> bool:
        """
        Conmuta el modelo de red neuronal global compartido entre 'Tri-clase' y '13 Clases',
        y activa o desactiva la inferencia por mosaicos/slicing SAHI.
        Ambas cámaras (superior e inferior) utilizarán inmediatamente la misma configuración.
        :param usar_13_clases: True para activar 13 Clases, False para modelo Tri-clase (Campeón V10).
        :param modo_sahi: True para habilitar inferencia por slicing SAHI multi-resolución.
        """
        with self._lock:
            self.es_modo_13clases = usar_13_clases
            self.modo_sahi = modo_sahi
            self._inicializar_modelo()
            sahi_txt = " + SAHI" if modo_sahi else ""
            modo_txt = f"{'13 Clases' if usar_13_clases else 'Tri-clase (Campeón V10)'}{sahi_txt}"
            print(f"[YOLODetector] Modelo global actualizado para ambas cámaras: {modo_txt}")
            return not self.modo_simulado

    def iniciar(self) -> bool:
        """
        Inicia los hilos de captura de video para visualización en vivo (modo preview dual).
        La inferencia del modelo YOLO permanece en espera hasta llamar a iniciar_clasificacion().
        """
        with self._lock:
            if self._ejecutando:
                return True

            self._ejecutando = True
            self._pausado = False
            self.clasificacion_activa = False
            self._evento_detener.clear()
            self._evento_nuevo_frame.clear()

            # Iniciar hilo 1: Captura de Video continua sincronizada a 30 FPS
            self._hilo_captura = threading.Thread(
                target=self._bucle_captura_video,
                daemon=True,
                name="HiloCapturaVideoDual"
            )
            self._hilo_captura.start()

            # Iniciar hilo 2: Inferencia YOLO y Fusión Booleana en paralelo
            self._hilo_inferencia = threading.Thread(
                target=self._bucle_inferencia_yolo,
                daemon=True,
                name="HiloInferenciaYOLODual"
            )
            self._hilo_inferencia.start()
            return True

    def iniciar_clasificacion(self) -> None:
        """Activa la inferencia del modelo YOLO y la clasificación continua."""
        with self._lock:
            self.seguidor_granos.reset()
            self.clasificacion_activa = True
            self._pausado = False
            self._evento_nuevo_frame.set()

    def pausar(self) -> None:
        """Pausa la clasificación y detiene la inferencia de YOLO (mantiene preview de cámaras)."""
        with self._lock:
            self.clasificacion_activa = False
            self._ultimas_detecciones = []
            self._ultimas_detecciones_top = []
            self._ultimas_detecciones_bottom = []
            self._latencia_inferencia_ms = 0.0
            self._fps_inferencia = 0.0
            self._evento_nuevo_frame.set()

    def reanudar(self) -> None:
        """Reanuda la clasificación activa con YOLO."""
        with self._lock:
            self.clasificacion_activa = True
            self._evento_nuevo_frame.set()

    def detener_clasificacion(self) -> None:
        """Detiene la clasificación activa volviendo al modo preview."""
        with self._lock:
            self.clasificacion_activa = False
            self.seguidor_granos.reset()
            self._ultimas_detecciones = []
            self._ultimas_detecciones_top = []
            self._ultimas_detecciones_bottom = []
            self._latencia_inferencia_ms = 0.0
            self._fps_inferencia = 0.0
            self._evento_nuevo_frame.set()

    def detener(self) -> None:
        """Detiene completamente la captura y libera el hardware de ambas cámaras."""
        with self._lock:
            self._ejecutando = False
            self._pausado = False
            self.clasificacion_activa = False
            self._evento_detener.set()
            self._evento_nuevo_frame.set()

        if self._hilo_captura and self._hilo_captura.is_alive():
            self._hilo_captura.join(timeout=1.0)
        if self._hilo_inferencia and self._hilo_inferencia.is_alive():
            self._hilo_inferencia.join(timeout=1.0)

        self._liberar_camara()

    def cambiar_fuentes_video(
        self, fuente_top: Union[int, str], fuente_bottom: Union[int, str]
    ) -> None:
        """
        Reconfigura dinámicamente ambas fuentes ópticas (Cámara Superior e Inferior)
        de forma segura y desacoplada del hilo de captura OpenCV.
        """
        with self._lock:
            self.fuente_video_top = fuente_top
            self.fuente_video_bottom = fuente_bottom
            self.fuente_video = fuente_top
            if self._ejecutando:
                self._solicitud_cambio_fuentes = (fuente_top, fuente_bottom)
            else:
                self._liberar_camara()
                self._abrir_camaras()

    def cambiar_fuente(self, nueva_fuente: Union[int, str]) -> None:
        """Alias para retrocompatibilidad, reconfigura la fuente superior."""
        self.cambiar_fuentes_video(nueva_fuente, self.fuente_video_bottom)

    @staticmethod
    def _probar_stream_real(cap: Any) -> bool:
        """
        Verifica si el objeto de captura realmente entrega un flujo dinámico de video en vivo
        en lugar de una pantalla estática congelada o splash screen de driver virtual.
        """
        try:
            ret1, f1 = cap.read()
            if not ret1 or f1 is None:
                return False
            ret2, f2 = cap.read()
            if not ret2 or f2 is None:
                return False
            diff = float(np.mean(np.abs(f1.astype(float) - f2.astype(float))))
            return diff > 0.0
        except Exception:
            return False

    @staticmethod
    def _es_fuente_demo(fuente: Any) -> bool:
        """Retorna True unicamente cuando la fuente fue configurada de forma explicita como demo."""
        return _es_fuente_demo(fuente)

    def _abrir_camaras(self) -> bool:
        """Abre ambas cámaras web con backend DirectShow en Windows para latencia mínima."""
        with self._camera_lock:
            # 1. Cámara Superior (Maestro)
            if _es_fuente_demo(self.fuente_video_top):
                print("[YOLODetector] Cámara Superior (Maestro) en modo simulación explícito (demo).")
                self._cap_top = None
                self._frame_top_es_real = False
            else:
                try:
                    src_top = int(self.fuente_video_top) if str(self.fuente_video_top).isdigit() else self.fuente_video_top
                    if isinstance(src_top, int):
                        self._cap_top = cv2.VideoCapture(src_top, cv2.CAP_DSHOW)
                        if not self._cap_top or not self._cap_top.isOpened():
                            self._cap_top = cv2.VideoCapture(src_top)
                    else:
                        self._cap_top = cv2.VideoCapture(src_top)

                    if not self._cap_top or not self._cap_top.isOpened():
                        print(f"[YOLODetector] Cámara superior {self.fuente_video_top} no disponible. Permanece sin señal (sin simulación automática).")
                        if self._cap_top is not None:
                            try:
                                self._cap_top.release()
                            except Exception:
                                pass
                        self._cap_top = None
                        self._frame_top_es_real = False
                    elif not self._probar_stream_real(self._cap_top):
                        print(f"[YOLODetector] Cámara superior {self.fuente_video_top} no entrega video real (dispositivo virtual o sin señal). Permanece sin señal (sin simulación automática).")
                        try:
                            self._cap_top.release()
                        except Exception:
                            pass
                        self._cap_top = None
                        self._frame_top_es_real = False
                    else:
                        self._cap_top.set(cv2.CAP_PROP_FRAME_WIDTH, self.resolucion_captura[0])
                        self._cap_top.set(cv2.CAP_PROP_FRAME_HEIGHT, self.resolucion_captura[1])
                        self._cap_top.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                        self._ultimo_frame_top_real_ts = time.time()
                        self._frame_top_es_real = True
                        print(f"[YOLODetector] Cámara superior (Maestro) {src_top} abierta exitosamente.")
                except Exception as e:
                    print(f"[YOLODetector] Error al abrir cámara superior ({e}). Permanece sin señal (sin simulación automática).")
                    self._cap_top = None
                    self._frame_top_es_real = False

            # 2. Cámara Inferior (Esclavo)
            if _es_fuente_demo(self.fuente_video_bottom):
                print("[YOLODetector] Cámara Inferior (Esclavo) en modo simulación explícito (demo).")
                self._cap_bottom = None
                self._frame_bottom_es_real = False
            else:
                try:
                    src_bot = int(self.fuente_video_bottom) if str(self.fuente_video_bottom).isdigit() else self.fuente_video_bottom
                    if isinstance(src_bot, int):
                        self._cap_bottom = cv2.VideoCapture(src_bot, cv2.CAP_DSHOW)
                        if not self._cap_bottom or not self._cap_bottom.isOpened():
                            self._cap_bottom = cv2.VideoCapture(src_bot)
                    else:
                        self._cap_bottom = cv2.VideoCapture(src_bot)

                    if not self._cap_bottom or not self._cap_bottom.isOpened():
                        print(f"[YOLODetector] Cámara inferior {self.fuente_video_bottom} no disponible. Permanece sin señal (sin simulación automática).")
                        if self._cap_bottom is not None:
                            try:
                                self._cap_bottom.release()
                            except Exception:
                                pass
                        self._cap_bottom = None
                        self._frame_bottom_es_real = False
                    elif not self._probar_stream_real(self._cap_bottom):
                        print(f"[YOLODetector] Cámara inferior {self.fuente_video_bottom} no entrega video real (dispositivo virtual o sin señal). Permanece sin señal (sin simulación automática).")
                        try:
                            self._cap_bottom.release()
                        except Exception:
                            pass
                        self._cap_bottom = None
                        self._frame_bottom_es_real = False
                    else:
                        self._cap_bottom.set(cv2.CAP_PROP_FRAME_WIDTH, self.resolucion_captura[0])
                        self._cap_bottom.set(cv2.CAP_PROP_FRAME_HEIGHT, self.resolucion_captura[1])
                        self._cap_bottom.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                        self._ultimo_frame_bottom_real_ts = time.time()
                        self._frame_bottom_es_real = True
                        print(f"[YOLODetector] Cámara inferior (Esclavo) {src_bot} abierta exitosamente.")
                except Exception as e:
                    print(f"[YOLODetector] Error al abrir cámara inferior ({e}). Permanece sin señal (sin simulación automática).")
                    self._cap_bottom = None
                    self._frame_bottom_es_real = False

            self._cap = self._cap_top
            self.es_dual_sincronizado = True
            return True

    def _abrir_camara(self) -> bool:
        """Alias de compatibilidad."""
        return self._abrir_camaras()

    def _liberar_camara(self) -> None:
        """Libera los recursos de hardware de ambas cámaras con seguridad."""
        with self._camera_lock:
            if self._cap_top is not None:
                try:
                    self._cap_top.release()
                except Exception:
                    pass
                self._cap_top = None

            if self._cap_bottom is not None:
                try:
                    self._cap_bottom.release()
                except Exception:
                    pass
                self._cap_bottom = None

            self._cap = None
            self._frame_top_es_real = False
            self._frame_bottom_es_real = False

    def _preparar_frame_inferior(self, frame_bottom: np.ndarray) -> np.ndarray:
        """
        Prepara el fotograma de la camara inferior segun MOPI_VOLTEO_INFERIOR:
        - "imagen": aplica cv2.flip(frame_bottom, 1) una sola vez antes de inferencia y renderizado.
        - "logico": retorna frame_bottom sin copiar ni voltear (la inversion ocurre en fusion OR).
        """
        if frame_bottom is None:
            return frame_bottom
        if getattr(self, "modo_volteo_inferior", "logico") == "imagen":
            return cv2.flip(frame_bottom, 1)
        return frame_bottom

    def _leer_frames_dual(self) -> Tuple[Optional[np.ndarray], Optional[np.ndarray]]:
        """Adquiere simultáneamente los fotogramas de la cámara superior e inferior."""
        frame_top = None
        frame_bottom = None
        bottom_aplicar_volteo = False

        with self._camera_lock:
            # 1. Lectura Superior (Maestro)
            if _es_fuente_demo(self.fuente_video_top):
                self._frame_top_es_real = False
                frame_top = self._generar_frame_sintetico()
            elif self._cap_top is None:
                self._frame_top_es_real = False
                frame_top = self._generar_frame_sin_senal("CAMARA SUPERIOR")
            else:
                try:
                    ret, f_top = self._cap_top.read()
                    if ret and f_top is not None:
                        frame_top = f_top
                        self._frame_top_es_real = True
                        self._ultimo_frame_top_real_ts = time.time()
                    else:
                        self._frame_top_es_real = False
                        frame_top = self._generar_frame_sin_senal("CAMARA SUPERIOR")
                except Exception:
                    self._frame_top_es_real = False
                    frame_top = self._generar_frame_sin_senal("CAMARA SUPERIOR")

            # 2. Lectura Inferior (Esclavo)
            if _es_fuente_demo(self.fuente_video_bottom):
                self._frame_bottom_es_real = False
                frame_bottom = self._generar_frame_sintetico_inferior()
                bottom_aplicar_volteo = True
            elif self._cap_bottom is None:
                self._frame_bottom_es_real = False
                frame_bottom = self._generar_frame_sin_senal("CAMARA INFERIOR")
                bottom_aplicar_volteo = False
            else:
                try:
                    ret, f_bot = self._cap_bottom.read()
                    if ret and f_bot is not None:
                        frame_bottom = f_bot
                        self._frame_bottom_es_real = True
                        self._ultimo_frame_bottom_real_ts = time.time()
                        bottom_aplicar_volteo = True
                    else:
                        self._frame_bottom_es_real = False
                        frame_bottom = self._generar_frame_sin_senal("CAMARA INFERIOR")
                        bottom_aplicar_volteo = False
                except Exception:
                    self._frame_bottom_es_real = False
                    frame_bottom = self._generar_frame_sin_senal("CAMARA INFERIOR")
                    bottom_aplicar_volteo = False

        # Aplicar volteo horizontal (si modo=="imagen") unicamente a frames reales o demo,
        # nunca al cartel estatico de SIN SENAL para evitar texto invertido en espejo.
        if frame_bottom is not None and bottom_aplicar_volteo:
            frame_bottom = self._preparar_frame_inferior(frame_bottom)

        return frame_top, frame_bottom

    def verificar_estado_camaras(self) -> Dict[str, Any]:
        """
        Evalúa si las cámaras superior e inferior están físicamente activas
        y transmitiendo fotogramas reales en vivo.
        """
        ahora = time.time()
        es_demo_top = _es_fuente_demo(self.fuente_video_top)
        es_demo_bottom = _es_fuente_demo(self.fuente_video_bottom)

        # Si aún no se han recibido frames del hilo pero los objetos de captura existen, intentar lectura rápida
        with self._camera_lock:
            if not es_demo_top and self._cap_top is not None and self._cap_top.isOpened():
                if ahora - self._ultimo_frame_top_real_ts > 3.0:
                    try:
                        ret, f = self._cap_top.read()
                        if ret and f is not None:
                            self._ultimo_frame_top_real_ts = time.time()
                    except Exception:
                        pass

            if not es_demo_bottom and self._cap_bottom is not None and self._cap_bottom.isOpened():
                if ahora - self._ultimo_frame_bottom_real_ts > 3.0:
                    try:
                        ret, f = self._cap_bottom.read()
                        if ret and f is not None:
                            self._ultimo_frame_bottom_real_ts = time.time()
                    except Exception:
                        pass

        top_activa = (
            not es_demo_top
            and self._cap_top is not None
            and self._cap_top.isOpened()
            and (time.time() - self._ultimo_frame_top_real_ts < 3.0)
        )
        bottom_activa = (
            not es_demo_bottom
            and self._cap_bottom is not None
            and self._cap_bottom.isOpened()
            and (time.time() - self._ultimo_frame_bottom_real_ts < 3.0)
        )

        return {
            "top_ok": top_activa,
            "bottom_ok": bottom_activa,
            "todas_ok": top_activa and bottom_activa,
            "ninguna_ok": not top_activa and not bottom_activa,
            "es_demo_top": es_demo_top,
            "es_demo_bottom": es_demo_bottom,
        }

    def _leer_frame(self) -> Optional[np.ndarray]:
        """Captura un frame de la cámara superior (para compatibilidad con tests y flujos simples)."""
        f_top, _ = self._leer_frames_dual()
        return f_top

    def _bucle_captura_video(self) -> None:
        """
        Hilo 1: Adquiere frames duales sincronizados (~30-60 FPS), anota ambas vistas
        y despacha a la cola de la UI.
        """
        self._abrir_camaras()
        ultimo_tiempo = time.perf_counter()

        while self._ejecutando:
            # 0. Atender solicitudes de cambio de fuentes ópticas en caliente de forma segura
            if self._solicitud_cambio_fuentes is not None or self._solicitud_cambio_fuente is not None:
                with self._lock:
                    if self._solicitud_cambio_fuentes is not None:
                        nueva_top, nueva_bot = self._solicitud_cambio_fuentes
                        self._solicitud_cambio_fuentes = None
                        self._solicitud_cambio_fuente = None
                    else:
                        nueva_top = self._solicitud_cambio_fuente
                        nueva_bot = self.fuente_video_bottom
                        self._solicitud_cambio_fuente = None

                    self._liberar_camara()
                    self.fuente_video = nueva_top
                    self.fuente_video_top = nueva_top
                    self.fuente_video_bottom = nueva_bot
                    self._abrir_camaras()
                    self._ultimas_detecciones = []
                    self._ultimas_detecciones_top = []
                    self._ultimas_detecciones_bottom = []
                    self._latencia_inferencia_ms = 0.0

            t_inicio = time.perf_counter()

            # 1. Leer frames sincronizados
            frame_top, frame_bottom = self._leer_frames_dual()
            if frame_top is None:
                if self._evento_detener.wait(timeout=0.02):
                    break
                continue
            if frame_bottom is None:
                if _es_fuente_demo(self.fuente_video_bottom):
                    frame_bottom = self._preparar_frame_inferior(self._generar_frame_sintetico_inferior())
                else:
                    frame_bottom = self._generar_frame_sin_senal("CAMARA INFERIOR")

            es_top_disponible = _es_fuente_demo(self.fuente_video_top) or getattr(self, "_frame_top_es_real", False)
            es_bot_disponible = _es_fuente_demo(self.fuente_video_bottom) or getattr(self, "_frame_bottom_es_real", False)

            # Guardar ultimo frame disponible sin cola en RAM y despertar inferencia por evento
            with self._lock:
                self._frame_top_reciente = frame_top.copy()
                self._frame_bottom_reciente = frame_bottom.copy()
                self._frame_reciente = frame_top.copy()

                if self.clasificacion_activa:
                    self._evento_nuevo_frame.set()
                    detecciones_actuales = [dict(d) for d in self._ultimas_detecciones]
                    detecciones_top_act = [dict(d) for d in self._ultimas_detecciones_top]
                    detecciones_bot_act = [dict(d) for d in self._ultimas_detecciones_bottom]
                    latencia_ms = self._latencia_inferencia_ms
                    ciclo_inf = self._ciclo_inferencia
                else:
                    detecciones_actuales = []
                    detecciones_top_act = []
                    detecciones_bot_act = []
                    latencia_ms = 0.0
                    ciclo_inf = 0

            # 2. Calcular FPS de la cámara
            t_ahora = time.perf_counter()
            delta = t_ahora - ultimo_tiempo
            ultimo_tiempo = t_ahora
            fps = 1.0 / max(delta, 1e-4)
            self._fps_captura = fps

            # 3. Evaluar disparo mecatrónico a ESP32 (si aún no fue evaluado en el hilo de inferencia)
            if self.clasificacion_activa and (detecciones_actuales or detecciones_bot_act):
                if detecciones_actuales and any("id_seguimiento" not in d for d in detecciones_actuales):
                    self._evaluar_disparo_esp32(detecciones_actuales)
                frame_top_anotado = (
                    self._dibujar_detecciones(frame_top, detecciones_actuales)
                    if es_top_disponible
                    else frame_top.copy()
                )
                frame_bottom_anotado = (
                    self._dibujar_detecciones_inferior(frame_bottom, detecciones_bot_act)
                    if es_bot_disponible
                    else frame_bottom.copy()
                )
            else:
                frame_top_anotado = frame_top.copy()
                if es_top_disponible:
                    self._dibujar_guias_canales_y_disparo(frame_top_anotado)
                frame_bottom_anotado = frame_bottom.copy()
                if es_bot_disponible:
                    self._dibujar_guias_canales_inferior(frame_bottom_anotado)

            # 4. Telemetría y estado de válvula neumática
            valvula_activa = any(
                d.get("es_defecto", False) and d.get("y_center", 0) >= self.linea_disparo_y
                for d in detecciones_actuales
            ) if self.clasificacion_activa else False

            self._dibujar_hud(frame_top_anotado, fps, latencia_ms, valvula_activa, len(detecciones_actuales))

            # 5. Codificar imágenes a Base64 Data URI y Bytes
            frame_bytes = self._frame_a_bytes(frame_top_anotado)
            frame_b64 = self._frame_a_base64(frame_top_anotado)

            payload = {
                "frame_bgr": frame_top_anotado,          # Compatibilidad retroactiva
                "frame_top": frame_top_anotado,          # Vista Cámara Superior (Master)
                "frame_bottom": frame_bottom_anotado,    # Vista Cámara Inferior (Slave)
                "frame_bytes": frame_bytes,
                "frame_base64": frame_b64,
                "frame_src": f"data:image/jpeg;base64,{frame_b64}",
                "detecciones": detecciones_actuales,     # Detecciones consolidadas con OR lógico
                "detecciones_top": detecciones_top_act,
                "detecciones_bottom": detecciones_bot_act,
                "fps": round(fps, 1),
                "latencia_ms": round(latencia_ms, 1),
                "valvula_activa": valvula_activa,
                "total_detectados": len(detecciones_actuales),
                "dual_sync": self.es_dual_sincronizado,
                "ciclo_inferencia": ciclo_inf,
            }

            # Enviar a cola descartando cuadros viejos
            if self.cola_salida.full():
                try:
                    self.cola_salida.get_nowait()
                except queue.Empty:
                    pass
            try:
                self.cola_salida.put_nowait(payload)
            except queue.Full:
                pass

            with self._lock:
                self._ultimo_frame_top_render = frame_top_anotado
                self._ultimo_frame_bottom_render = frame_bottom_anotado

            # Solo en modo puramente sintetico limitar a ~30 FPS para evitar 100% CPU en demo;
            # con hardware real la captura fluye al ritmo nativo de la camara.
            if self._cap_top is None and self._cap_bottom is None:
                tiempo_trabajo = time.perf_counter() - t_inicio
                tiempo_dormir = max(0.001, (1.0 / 30.0) - tiempo_trabajo)
                self._evento_detener.wait(timeout=tiempo_dormir)

        self._liberar_camara()

    def _bucle_inferencia_yolo(self) -> None:
        """
        Hilo 2: Ejecuta inferencia YOLO por evento en paralelo para ambas cámaras
        cuando la clasificación está activa, sin techo rígido salvo MOPI_FPS_LIMITE.
        Aplica la fusión lógica booleana OR inclusivo entre caras dorsal y ventral.
        """
        ultimo_ciclo_t: Optional[float] = None
        while self._ejecutando:
            # Esperar nuevo fotograma por evento (0 % CPU cuando no hay cuadros nuevos)
            self._evento_nuevo_frame.wait(timeout=0.1)
            if not self._ejecutando:
                break

            if not self.clasificacion_activa:
                with self._lock:
                    self._ultimas_detecciones = []
                    self._ultimas_detecciones_top = []
                    self._ultimas_detecciones_bottom = []
                    self._latencia_inferencia_ms = 0.0
                    self._fps_inferencia = 0.0
                ultimo_ciclo_t = None
                self._evento_nuevo_frame.clear()
                continue

            # Limpiar el evento ANTES de tomar el snapshot para no perder cuadros entrantes
            self._evento_nuevo_frame.clear()
            frame_top_para_inferir = None
            frame_bottom_para_inferir = None
            with self._lock:
                if self._frame_top_reciente is not None:
                    frame_top_para_inferir = self._frame_top_reciente.copy()
                if self._frame_bottom_reciente is not None:
                    frame_bottom_para_inferir = self._frame_bottom_reciente.copy()

            if frame_top_para_inferir is None:
                continue

            t0 = time.perf_counter()
            # 1. Inferencia en Cámara Superior (Maestro / Cara Dorsal)
            detecciones_top = self._ejecutar_inferencia(frame_top_para_inferir)

            # 2. Inferencia en Cámara Inferior (Esclavo / Cara Ventral)
            if frame_bottom_para_inferir is not None:
                detecciones_bottom = self._ejecutar_inferencia_bottom(frame_bottom_para_inferir, detecciones_top)
            else:
                detecciones_bottom = []

            # 3. Fusión Booleana OR Inclusivo (inversion logica solo si modo == "logico")
            if not detecciones_top and detecciones_bottom and self._cap_top is None and self._cap_bottom is not None:
                detecciones_fusionadas = [dict(d) for d in detecciones_bottom]
            else:
                ancho_bot = (
                    frame_bottom_para_inferir.shape[1]
                    if frame_bottom_para_inferir is not None
                    and hasattr(frame_bottom_para_inferir, "shape")
                    and len(frame_bottom_para_inferir.shape) >= 2
                    else ANCHO_BANDA_PX
                )
                invertir_en_fusion = getattr(self, "modo_volteo_inferior", "logico") == "logico"
                detecciones_fusionadas = fusionar_detecciones_doble_camara(
                    detecciones_top,
                    detecciones_bottom,
                    tolerancia_x_px=self.tolerancia_x_match,
                    invertir_x_bottom=invertir_en_fusion,
                    ancho_frame_px=ancho_bot,
                )

            # 4. Actualizar seguimiento de granos y disparo una única vez por ciclo real de inferencia
            if self.clasificacion_activa and detecciones_fusionadas:
                self._evaluar_disparo_esp32(detecciones_fusionadas)

            t1 = time.perf_counter()
            latencia_ms = (t1 - t0) * 1000.0
            dt_ciclo = (
                (t1 - ultimo_ciclo_t)
                if (ultimo_ciclo_t is not None and (t1 - ultimo_ciclo_t) < 1.0)
                else (t1 - t0)
            )
            ultimo_ciclo_t = t1
            fps_inf = 1.0 / max(dt_ciclo, 1e-4)

            with self._lock:
                self._ciclo_inferencia += 1
                self._ultimas_detecciones = detecciones_fusionadas
                self._ultimas_detecciones_top = detecciones_top
                self._ultimas_detecciones_bottom = detecciones_bottom
                self._latencia_inferencia_ms = latencia_ms
                self._fps_inferencia = fps_inf

            if getattr(self, "fps_limite_inferencia", 0.0) > 0:
                restante = (1.0 / self.fps_limite_inferencia) - (time.perf_counter() - t0)
                if restante > 0:
                    self._evento_detener.wait(timeout=restante)

    def _preprocesar_frame_inferencia(self, frame: np.ndarray) -> np.ndarray:
        """Aplica normalización lumínica CLAHE al fotograma antes de inferir si está habilitada."""
        if getattr(self, "usar_clahe", False):
            return aplicar_normalizacion_clahe(
                frame,
                clip_limit=getattr(self, "clahe_clip_limit", MOPI_CLAHE_CLIP_LIMIT_DEFAULT),
                tile_grid_size=getattr(self, "clahe_tile_grid", MOPI_CLAHE_TILE_GRID_DEFAULT),
            )
        return frame

    def _ejecutar_inferencia_sahi(
        self, frame: np.ndarray, es_bottom: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Ejecuta inferencia asistida por mosaicos/slicing (SAHI nativo de ultra-alta velocidad).
        Divide el cuadro en parches superpuestos (320x320 con solapamiento) y combina con el cuadro completo,
        reproyecta las coordenadas relativas al espacio global del frame y aplica NMS (Non-Maximum Suppression).
        """
        if self.modo_simulado or self.modelo is None:
            if es_bottom:
                return self._simular_detecciones_bottom([], frame.shape)
            return self._simular_detecciones(frame.shape)

        frame_proc = self._preprocesar_frame_inferencia(frame)
        h_img, w_img = frame_proc.shape[:2]
        slice_w, slice_h = 320, 320
        overlap = 0.20
        step_x = max(64, int(slice_w * (1.0 - overlap)))
        step_y = max(64, int(slice_h * (1.0 - overlap)))

        # Generar coordenadas de las ventanas deslizantes (slices)
        slices = []
        y = 0
        while y < h_img:
            y_fin = min(y + slice_h, h_img)
            y_ini = max(0, y_fin - slice_h)
            x = 0
            while x < w_img:
                x_fin = min(x + slice_w, w_img)
                x_ini = max(0, x_fin - slice_w)
                slices.append((x_ini, y_ini, x_fin, y_fin))
                if x_fin >= w_img:
                    break
                x += step_x
            if y_fin >= h_img:
                break
            y += step_y

        cajas_brutas = []  # [x, y, w, h] para NMS
        scores = []
        clases = []

        # 1. Inferencia sobre el frame completo a resolución nativa (640) para contexto global
        imgsz_global = getattr(self, "imgsz_inferencia", 640)
        try:
            res_global = self.modelo(frame_proc, imgsz=imgsz_global, conf=self.confianza_minima, verbose=False)
            for r in res_global:
                for box in r.boxes:
                    c_id = int(box.cls[0].item())
                    conf = float(box.conf[0].item())
                    x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                    cajas_brutas.append([x1, y1, x2 - x1, y2 - y1])
                    scores.append(conf)
                    clases.append(c_id)
        except Exception as e:
            logger.debug(f"[SAHI] Error en inferencia global: {e}")

        # 2. Inferencia en cada ventana deslizante (slice)
        for (x_ini, y_ini, x_fin, y_fin) in slices:
            crop = frame_proc[y_ini:y_fin, x_ini:x_fin]
            if crop.size == 0:
                continue
            try:
                res_slice = self.modelo(crop, imgsz=320, conf=self.confianza_minima, verbose=False)
                for r in res_slice:
                    for box in r.boxes:
                        c_id = int(box.cls[0].item())
                        conf = float(box.conf[0].item())
                        bx1, by1, bx2, by2 = [int(v) for v in box.xyxy[0].tolist()]
                        # Reproyectar a coordenadas globales del frame
                        gx1 = bx1 + x_ini
                        gy1 = by1 + y_ini
                        gx2 = bx2 + x_ini
                        gy2 = by2 + y_ini
                        cajas_brutas.append([gx1, gy1, gx2 - gx1, gy2 - gy1])
                        scores.append(conf)
                        clases.append(c_id)
            except Exception as e:
                logger.debug(f"[SAHI] Error en inferencia de recorte: {e}")

        if not cajas_brutas:
            return []

        # 3. Non-Maximum Suppression (NMS) multi-escala
        indices = cv2.dnn.NMSBoxes(cajas_brutas, scores, score_threshold=self.confianza_minima, nms_threshold=0.45)

        detecciones = []
        if len(indices) > 0:
            for idx in indices.flatten():
                x, y, w, h = cajas_brutas[idx]
                x1, y1, x2, y2 = x, y, x + w, y + h
                clase_id = clases[idx]
                confianza = scores[idx]

                if self.es_modo_13clases:
                    nombre_clase = self.NOMBRES_CLASES_DEFECTO.get(clase_id, f"Clase_{clase_id}")
                    es_sano = clase_id in (2, 9) or "Bueno" in nombre_clase
                else:
                    nombre_clase = self.NOMBRES_CLASES_TRICLASE.get(clase_id, f"Clase_{clase_id}")
                    es_sano = clase_id in (0, 1) or "Bueno" in nombre_clase

                x_center, y_center = calcular_centroide((x1, y1, x2, y2))
                canal = asignar_canal(x_center)

                det_dict = {
                    "clase_id": clase_id,
                    "nombre_clase": nombre_clase,
                    "confianza": round(confianza, 2),
                    "caja": (x1, y1, x2, y2),
                    "centroide": (x_center, y_center),
                    "x_center": x_center,
                    "y_center": y_center,
                    "canal": canal,
                    "es_defecto": not es_sano,
                }
                if es_bottom:
                    det_dict["es_camara_inferior"] = True
                detecciones.append(det_dict)

        return detecciones

    def _ejecutar_inferencia(self, frame: np.ndarray) -> List[Dict[str, Any]]:
        """Ejecuta YOLO optimizado con resolución nativa (640) y normalización CLAHE sobre la cámara superior."""
        es_top_demo = _es_fuente_demo(self.fuente_video_top)
        if not es_top_demo and (self._cap_top is None or not getattr(self, "_frame_top_es_real", False)):
            return []
        if es_top_demo:
            return self._simular_detecciones(frame.shape)
        if self.modo_simulado or self.modelo is None:
            return self._simular_detecciones(frame.shape)

        if self.modo_sahi:
            return self._ejecutar_inferencia_sahi(frame, es_bottom=False)

        frame_proc = self._preprocesar_frame_inferencia(frame)
        imgsz_val = getattr(self, "imgsz_inferencia", 640)
        detecciones = []
        try:
            resultados = self.modelo(frame_proc, imgsz=imgsz_val, conf=self.confianza_minima, verbose=False)
            for r in resultados:
                for box in r.boxes:
                    clase_id = int(box.cls[0].item())
                    confianza = float(box.conf[0].item())
                    x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]

                    if self.es_modo_13clases:
                        nombre_clase = self.NOMBRES_CLASES_DEFECTO.get(clase_id, f"Clase_{clase_id}")
                        es_sano = clase_id in (2, 9) or "Bueno" in nombre_clase
                    else:
                        nombre_clase = self.NOMBRES_CLASES_TRICLASE.get(clase_id, f"Clase_{clase_id}")
                        es_sano = clase_id in (0, 1) or "Bueno" in nombre_clase
                    x_center, y_center = calcular_centroide((x1, y1, x2, y2))
                    canal = asignar_canal(x_center)

                    detecciones.append({
                        "clase_id": clase_id,
                        "nombre_clase": nombre_clase,
                        "confianza": round(confianza, 2),
                        "caja": (x1, y1, x2, y2),
                        "centroide": (x_center, y_center),
                        "x_center": x_center,
                        "y_center": y_center,
                        "canal": canal,
                        "es_defecto": not es_sano,
                    })
        except Exception as e:
            print(f"[YOLODetector] Error en inferencia cámara superior: {e}")
            detecciones = []
        return detecciones

    def _ejecutar_inferencia_bottom(
        self, frame: np.ndarray, detecciones_top: Optional[List[Dict[str, Any]]] = None
    ) -> List[Dict[str, Any]]:
        """Inferencia para la cámara inferior (reverso / ventral) con resolución nativa (640) y CLAHE."""
        es_bottom_demo = _es_fuente_demo(self.fuente_video_bottom)
        if not es_bottom_demo and (self._cap_bottom is None or not getattr(self, "_frame_bottom_es_real", False)):
            return []
        if es_bottom_demo:
            return self._simular_detecciones_bottom(detecciones_top or [], frame.shape)
        if self.modo_simulado or self.modelo is None:
            return self._simular_detecciones_bottom(detecciones_top or [], frame.shape)

        if self.modo_sahi:
            return self._ejecutar_inferencia_sahi(frame, es_bottom=True)

        frame_proc = self._preprocesar_frame_inferencia(frame)
        imgsz_val = getattr(self, "imgsz_inferencia", 640)
        detecciones = []
        try:
            resultados = self.modelo(frame_proc, imgsz=imgsz_val, conf=self.confianza_minima, verbose=False)
            for r in resultados:
                for box in r.boxes:
                    clase_id = int(box.cls[0].item())
                    confianza = float(box.conf[0].item())
                    x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]

                    if self.es_modo_13clases:
                        nombre_clase = self.NOMBRES_CLASES_DEFECTO.get(clase_id, f"Clase_{clase_id}")
                        es_sano = clase_id in (2, 9) or "Bueno" in nombre_clase
                    else:
                        nombre_clase = self.NOMBRES_CLASES_TRICLASE.get(clase_id, f"Clase_{clase_id}")
                        es_sano = clase_id in (0, 1) or "Bueno" in nombre_clase
                    x_center, y_center = calcular_centroide((x1, y1, x2, y2))
                    canal = asignar_canal(x_center)

                    detecciones.append({
                        "clase_id": clase_id,
                        "nombre_clase": nombre_clase,
                        "confianza": round(confianza, 2),
                        "caja": (x1, y1, x2, y2),
                        "centroide": (x_center, y_center),
                        "x_center": x_center,
                        "y_center": y_center,
                        "canal": canal,
                        "es_defecto": not es_sano,
                        "es_camara_inferior": True,
                    })
        except Exception as e:
            print(f"[YOLODetector] Error en inferencia cámara inferior: {e}")
            detecciones = []
        return detecciones

    def _evaluar_disparo_esp32(self, detecciones: List[Dict[str, Any]]) -> List[int]:
        """
        Lógica de Disparo y Garantía Anti-Duplicidad (ESP32):
        Utiliza el SeguidorGranos para despachar la señal de eyección exactamente
        una única vez cuando el grano defectuoso cruza la línea Y >= 500.
        """
        canales_a_disparar = self.seguidor_granos.actualizar_y_filtrar_disparos(
            detecciones, linea_disparo_y=self.linea_disparo_y
        )

        for canal in canales_a_disparar:
            print(f"[ACTUACION] Defecto en Canal {canal} - Enviando señal a ESP32...")
            if self.esp32_bridge:
                try:
                    self.esp32_bridge.disparar_canal(canal)
                except Exception as e:
                    print(f"[YOLODetector] Error al disparar canal en ESP32: {e}")
            if self.callback_actuacion:
                try:
                    det_asociada = next(
                        (d for d in detecciones if d.get("canal") == canal and d.get("es_defecto")),
                        {}
                    )
                    self.callback_actuacion(canal, det_asociada)
                except Exception as e:
                    print(f"[YOLODetector] Error en callback de actuación: {e}")

        return canales_a_disparar

    def _dibujar_guias_canales_y_disparo(self, frame: np.ndarray) -> None:
        """
        Dibuja sobre el frame de la cámara superior (Master):
        1. 5 líneas divisorias verticales para los 4 canales virtuales (cada 160 px en 640 px).
        2. Línea horizontal roja en Y = 500 ('Línea de Disparo' / Trigger Line).
        """
        h, w = frame.shape[:2]

        # 1. 5 Líneas divisorias verticales para 4 canales (x = 0, 160, 320, 480, 639)
        paso_canal = w / float(NUM_CANALES_VIRTUALES)
        for i in range(NUM_CANALES_VIRTUALES + 1):
            x = min(int(round(i * paso_canal)), w - 1)
            cv2.line(frame, (x, 0), (x, h), (180, 180, 180), 1, cv2.LINE_AA)
            if i < NUM_CANALES_VIRTUALES:
                x_centro = int((i + 0.5) * paso_canal)
                cv2.putText(
                    frame,
                    f"CANAL {i}",
                    (x_centro - 28, 48),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.36,
                    (130, 145, 160),
                    1,
                    cv2.LINE_AA,
                )

        # 2. Línea de disparo horizontal roja en Y = linea_disparo_y
        y_disparo = min(self.linea_disparo_y, h - 5)
        cv2.line(frame, (0, y_disparo), (w, y_disparo), (0, 0, 255), 2, cv2.LINE_AA)
        cv2.putText(
            frame,
            f"LINEA DE DISPARO (Y={y_disparo})",
            (10, max(18, y_disparo - 8)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.42,
            (0, 0, 255),
            1,
            cv2.LINE_AA,
        )

        # 3. Previsualización discontinua (dashed line) si el slider está en ajuste
        if self.y_trigger_preview is not None:
            y_prev = min(max(5, self.y_trigger_preview), h - 5)
            paso = 16
            for x in range(0, w, paso):
                if (x // paso) % 2 == 0:
                    cv2.line(frame, (x, y_prev), (min(x + paso // 2, w), y_prev), (0, 215, 255), 2, cv2.LINE_AA)
            cv2.putText(
                frame,
                f"PREV TRIGGER (Y={y_prev})",
                (w - 230, max(18, y_prev - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.38,
                (0, 215, 255),
                1,
                cv2.LINE_AA,
            )

    def _dibujar_guias_canales_inferior(self, frame: np.ndarray) -> None:
        """
        Dibuja las líneas divisorias de canales para la cámara inferior (Slave).
        IMPORTANTE: La cámara inferior NO calcula línea de disparo ni dibuja línea roja en Y=500.
        """
        h, w = frame.shape[:2]
        paso_canal = w / float(NUM_CANALES_VIRTUALES)
        for i in range(NUM_CANALES_VIRTUALES + 1):
            x = min(int(round(i * paso_canal)), w - 1)
            cv2.line(frame, (x, 0), (x, h), (170, 175, 180), 1, cv2.LINE_AA)
            if i < NUM_CANALES_VIRTUALES:
                x_centro = int((i + 0.5) * paso_canal)
                cv2.putText(
                    frame,
                    f"CANAL {i}",
                    (x_centro - 28, 48),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.36,
                    (110, 125, 140),
                    1,
                    cv2.LINE_AA,
                )

    def _dibujar_detecciones(self, frame: np.ndarray, detecciones: List[Dict[str, Any]]) -> np.ndarray:
        """
        Dibuja las guías espaciales, línea de disparo, cajas delimitadoras y centroides en la cámara superior.
        - Grano Defecto: Centroide rojo con aro blanco y etiqueta de canal C{canal}.
        - Grano Sano: Centroide verde con aro blanco.
        - Fusión OR: Etiqueta [OR:REV] si el defecto fue descubierto en la cara ventral.
        """
        frame_anotado = frame.copy()
        self._dibujar_guias_canales_y_disparo(frame_anotado)

        for det in detecciones:
            x1, y1, x2, y2 = det["caja"]
            nombre = det.get("nombre_clase", "Grano")
            conf = det.get("confianza", 0.0)
            es_defecto = det.get("es_defecto", False)
            origen = det.get("origen_defecto", "")
            id_seg = det.get("id_seguimiento")

            cx = det.get("x_center")
            cy = det.get("y_center")
            if cx is None or cy is None:
                cx, cy = calcular_centroide((x1, y1, x2, y2))
                det["x_center"] = cx
                det["y_center"] = cy
                det["centroide"] = (cx, cy)

            canal = det.get("canal", asignar_canal(cx))
            det["canal"] = canal

            color = self.COLOR_DEFECTO_BGR if es_defecto else self.COLOR_SANO_BGR

            id_str = f"#{id_seg} " if id_seg is not None else ""
            tag_or = " [OR:REV]" if origen == "BOTTOM" else ""
            etiqueta = f"{id_str}{nombre} {int(conf * 100)}% [C{canal}]{tag_or}"

            # Caja delimitadora (Bounding Box)
            cv2.rectangle(frame_anotado, (x1, y1), (x2, y2), color, 2)
            (tw, th), _ = cv2.getTextSize(etiqueta, cv2.FONT_HERSHEY_SIMPLEX, 0.40, 1)
            cv2.rectangle(frame_anotado, (x1, max(0, y1 - th - 6)), (x1 + tw + 6, max(th + 6, y1)), color, -1)
            cv2.putText(
                frame_anotado,
                etiqueta,
                (x1 + 3, max(th, y1 - 3)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.40,
                (255, 255, 255),
                1,
                cv2.LINE_AA,
            )

            # Dibujo del Centroide del grano
            if es_defecto:
                cv2.circle(frame_anotado, (cx, cy), 5, (0, 0, 255), -1, cv2.LINE_AA)
                cv2.circle(frame_anotado, (cx, cy), 8, (255, 255, 255), 1, cv2.LINE_AA)
                if cy >= self.linea_disparo_y:
                    cv2.circle(frame_anotado, (cx, cy), 13, (0, 255, 255), 2, cv2.LINE_AA)
            else:
                cv2.circle(frame_anotado, (cx, cy), 4, self.COLOR_SANO_BGR, -1, cv2.LINE_AA)
                cv2.circle(frame_anotado, (cx, cy), 6, (255, 255, 255), 1, cv2.LINE_AA)

        return frame_anotado

    def _dibujar_detecciones_inferior(
        self, frame: np.ndarray, detecciones_bottom: List[Dict[str, Any]]
    ) -> np.ndarray:
        """
        Dibuja sobre el frame de la cámara inferior únicamente las cajas delimitadoras
        y etiquetas diagnósticas de la cara ventral. Sin línea de disparo.
        """
        frame_anotado = frame.copy()
        self._dibujar_guias_canales_inferior(frame_anotado)

        for det in detecciones_bottom:
            x1, y1, x2, y2 = det["caja"]
            nombre = det.get("nombre_clase", "Ventral")
            conf = det.get("confianza", 0.0)
            es_defecto = det.get("es_defecto", False)
            cx = det.get("x_center", 0)
            cy = det.get("y_center", 0)
            canal = det.get("canal", asignar_canal(cx))

            color = self.COLOR_DEFECTO_BGR if es_defecto else self.COLOR_SANO_BGR
            etiqueta = f"[Ventral] {nombre} {int(conf * 100)}% [C{canal}]"

            cv2.rectangle(frame_anotado, (x1, y1), (x2, y2), color, 2)
            (tw, th), _ = cv2.getTextSize(etiqueta, cv2.FONT_HERSHEY_SIMPLEX, 0.40, 1)
            cv2.rectangle(frame_anotado, (x1, max(0, y1 - th - 6)), (x1 + tw + 6, max(th + 6, y1)), color, -1)
            cv2.putText(
                frame_anotado,
                etiqueta,
                (x1 + 3, max(th, y1 - 3)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.40,
                (255, 255, 255),
                1,
                cv2.LINE_AA,
            )

            # Centroide ventral
            if es_defecto:
                cv2.circle(frame_anotado, (cx, cy), 5, (0, 0, 255), -1, cv2.LINE_AA)
                cv2.circle(frame_anotado, (cx, cy), 8, (255, 255, 255), 1, cv2.LINE_AA)
            else:
                cv2.circle(frame_anotado, (cx, cy), 4, self.COLOR_SANO_BGR, -1, cv2.LINE_AA)

        return frame_anotado

    def _dibujar_hud(
        self,
        frame: np.ndarray,
        fps: float,
        latencia_ms: float,
        valvula_activa: bool,
        total_granos: int,
    ) -> None:
        """
        Telemetría integrada en la UI: La información de FPS, estado y conteo
        se muestra en los badges flotantes nativos del HMI CustomTkinter,
        por lo que no se añade ninguna barra opaca que obstruya la visión.
        """
        return

    def _generar_frame_sin_senal(self, etiqueta: str) -> np.ndarray:
        """Genera un cartel estatico legible de sin senal cuando falta una camara fisica."""
        w, h = self.resolucion_captura
        frame = np.full((h, w, 3), (24, 24, 28), dtype=np.uint8)
        cv2.rectangle(frame, (24, 24), (w - 24, h - 24), (72, 76, 84), 2)

        titulo = f"{etiqueta} SIN SENAL"
        subtitulo = "Sin camara fisica conectada"

        (tw1, th1), _ = cv2.getTextSize(titulo, cv2.FONT_HERSHEY_SIMPLEX, 0.85, 2)
        (tw2, th2), _ = cv2.getTextSize(subtitulo, cv2.FONT_HERSHEY_SIMPLEX, 0.60, 1)

        x1 = max(28, (w - tw1) // 2)
        y1 = max(th1 + 32, (h // 2) - 10)
        x2 = max(28, (w - tw2) // 2)
        y2 = min(h - 32, (h // 2) + th2 + 18)

        cv2.putText(frame, titulo, (x1, y1), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (235, 238, 242), 2, cv2.LINE_AA)
        cv2.putText(frame, subtitulo, (x2, y2), cv2.FONT_HERSHEY_SIMPLEX, 0.60, (170, 176, 186), 1, cv2.LINE_AA)
        return frame

    def _generar_frame_sintetico(self) -> np.ndarray:
        """Genera un fondo sintético animado para la cámara superior (Master)."""
        w, h = self.resolucion_captura
        frame = np.full((h, w, 3), (240, 238, 235), dtype=np.uint8)

        cv2.rectangle(frame, (40, 45), (w - 40, h - 45), (210, 205, 200), -1)
        cv2.rectangle(frame, (40, 45), (w - 40, h - 45), (160, 150, 140), 2)

        offset = int(time.time() * 60) % 40
        for y in range(45 + offset, h - 45, 40):
            cv2.line(frame, (45, y), (w - 45, y), (195, 190, 185), 1)

        return frame

    def _generar_frame_sintetico_inferior(self) -> np.ndarray:
        """Genera un fondo sintético animado para la cámara inferior (Slave / Ventral)."""
        w, h = self.resolucion_captura
        frame = np.full((h, w, 3), (225, 230, 235), dtype=np.uint8)

        cv2.rectangle(frame, (40, 45), (w - 40, h - 45), (190, 195, 200), -1)
        cv2.rectangle(frame, (40, 45), (w - 40, h - 45), (140, 145, 150), 2)

        offset = int(time.time() * 60) % 40
        for y in range(45 + offset, h - 45, 40):
            cv2.line(frame, (45, y), (w - 45, y), (180, 185, 190), 1)

        return frame

    def _simular_detecciones(self, shape: tuple) -> List[Dict[str, Any]]:
        """Genera detecciones de prueba con coordenadas espaciales completas para el modo demo."""
        h, w = shape[:2]
        import random
        num_granos = random.randint(1, 3)
        detecciones = []
        if self.es_modo_13clases:
            ids = [0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 9, 10, 11, 12]
            nombre_map = self.NOMBRES_CLASES_DEFECTO
            es_sano_fn = lambda cid, nom: cid in (2, 9) or "Bueno" in nom
        else:
            ids = [0, 0, 1, 1, 2]
            nombre_map = self.NOMBRES_CLASES_TRICLASE
            es_sano_fn = lambda cid, nom: cid in (0, 1) or "Bueno" in nom

        for _ in range(num_granos):
            gx = random.randint(50, max(70, w - 140))
            gy = random.randint(60, max(100, h - 90))
            gw = random.randint(45, 75)
            gh = random.randint(35, 60)
            c_id = random.choice(ids)
            nombre = nombre_map.get(c_id, "Arabica_Bueno")
            es_sano = es_sano_fn(c_id, nombre)

            caja = (gx, gy, gx + gw, gy + gh)
            cx, cy = calcular_centroide(caja)
            canal = asignar_canal(cx)

            detecciones.append({
                "clase_id": c_id,
                "nombre_clase": nombre,
                "confianza": round(random.uniform(0.78, 0.96), 2),
                "caja": caja,
                "centroide": (cx, cy),
                "x_center": cx,
                "y_center": cy,
                "canal": canal,
                "es_defecto": not es_sano,
            })
        return detecciones

    def _simular_detecciones_bottom(
        self, detecciones_top: List[Dict[str, Any]], shape: tuple
    ) -> List[Dict[str, Any]]:
        """
        Simula detecciones en la cara ventral sincronizadas espacialmente con las detecciones
        de la cámara superior para validar la fusión OR en modo demo/offline.
        """
        import random
        detecciones_bot = []
        for det_top in detecciones_top:
            if random.random() < 0.85:
                cx_top = det_top.get("x_center", 320)
                cy_top = det_top.get("y_center", 320)
                # Pequeña variación espacial delta_x <= 15 px (dentro de tolerancia_x 25 px)
                delta_x = random.randint(-12, 12)
                if getattr(self, "modo_volteo_inferior", "logico") == "logico":
                    canal_top = det_top.get("canal", asignar_canal(cx_top))
                    cx_bot = max(20, min(ANCHO_BANDA_PX - 20, (ANCHO_BANDA_PX - cx_top) + delta_x))
                    canal = max(0, min((NUM_CARRILES_ACTUACION - 1) - canal_top, NUM_CARRILES_ACTUACION - 1))
                else:
                    cx_bot = max(20, min(ANCHO_BANDA_PX - 20, cx_top + delta_x))
                    canal = asignar_canal(cx_bot)
                cy_bot = max(20, min(620, cy_top + random.randint(-15, 15)))

                top_es_def = det_top.get("es_defecto", False)
                if self.es_modo_13clases:
                    if not top_es_def and random.random() < 0.35:
                        c_id = 1  # Brocado ventral en grano aparentemente sano arriba
                        nombre = "Arabica_Brocado"
                        es_def = True
                    elif top_es_def:
                        c_id = det_top.get("clase_id", 1)
                        nombre = det_top.get("nombre_clase", "Arabica_Brocado")
                        es_def = True
                    else:
                        c_id = 2
                        nombre = "Arabica_Bueno"
                        es_def = False
                else:
                    if not top_es_def and random.random() < 0.35:
                        c_id = 2  # Grano_Defecto ventral
                        nombre = "Grano_Defecto"
                        es_def = True
                    elif top_es_def:
                        c_id = 2
                        nombre = "Grano_Defecto"
                        es_def = True
                    else:
                        c_id = det_top.get("clase_id", 0)
                        nombre = self.NOMBRES_CLASES_TRICLASE.get(c_id, "Arabica_Bueno")
                        es_def = False

                gw = random.randint(45, 75)
                gh = random.randint(35, 60)
                caja = (cx_bot - gw // 2, cy_bot - gh // 2, cx_bot + gw // 2, cy_bot + gh // 2)

                detecciones_bot.append({
                    "clase_id": c_id,
                    "nombre_clase": nombre,
                    "confianza": round(random.uniform(0.75, 0.95), 2),
                    "caja": caja,
                    "centroide": (cx_bot, cy_bot),
                    "x_center": cx_bot,
                    "y_center": cy_bot,
                    "canal": canal,
                    "es_defecto": es_def,
                    "es_camara_inferior": True,
                })
        return detecciones_bot

    def _frame_a_bytes(self, frame: np.ndarray) -> bytes:
        """Convierte frame BGR a bytes JPEG."""
        ret, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if not ret:
            return b""
        return buffer.tobytes()

    def _frame_a_base64(self, frame: np.ndarray) -> str:
        """Convierte frame BGR a cadena base64 JPEG."""
        ret, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
        if not ret:
            return ""
        return base64.b64encode(buffer).decode("utf-8")

    def _procesar_frame(self, frame: np.ndarray) -> tuple:
        """Compatibilidad para tests unitarios."""
        frame_bottom_prep = self._preparar_frame_inferior(frame)
        dets_top = self._ejecutar_inferencia(frame)
        dets_bot = self._ejecutar_inferencia_bottom(frame_bottom_prep, dets_top)
        ancho_bot = (
            frame_bottom_prep.shape[1]
            if frame_bottom_prep is not None and hasattr(frame_bottom_prep, "shape") and len(frame_bottom_prep.shape) >= 2
            else ANCHO_BANDA_PX
        )
        invertir_en_fusion = getattr(self, "modo_volteo_inferior", "logico") == "logico"
        dets_fused = fusionar_detecciones_doble_camara(
            dets_top,
            dets_bot,
            self.tolerancia_x_match,
            invertir_x_bottom=invertir_en_fusion,
            ancho_frame_px=ancho_bot,
        )
        self._evaluar_disparo_esp32(dets_fused)
        dibujado = self._dibujar_detecciones(frame, dets_fused)
        return dets_fused, dibujado

    def _procesar_frame_dual(self, frame_top: np.ndarray, frame_bottom: np.ndarray) -> tuple:
        """Procesamiento síncrono para inspección dual y tests unitarios."""
        frame_bottom_prep = self._preparar_frame_inferior(frame_bottom) if frame_bottom is not None else None
        dets_top = self._ejecutar_inferencia(frame_top)
        dets_bot = self._ejecutar_inferencia_bottom(frame_bottom_prep, dets_top) if frame_bottom_prep is not None else []
        ancho_bot = (
            frame_bottom_prep.shape[1]
            if frame_bottom_prep is not None and hasattr(frame_bottom_prep, "shape") and len(frame_bottom_prep.shape) >= 2
            else ANCHO_BANDA_PX
        )
        invertir_en_fusion = getattr(self, "modo_volteo_inferior", "logico") == "logico"
        dets_fused = fusionar_detecciones_doble_camara(
            dets_top,
            dets_bot,
            self.tolerancia_x_match,
            invertir_x_bottom=invertir_en_fusion,
            ancho_frame_px=ancho_bot,
        )
        self._evaluar_disparo_esp32(dets_fused)
        dibujado_top = self._dibujar_detecciones(frame_top, dets_fused)
        dibujado_bot = (
            self._dibujar_detecciones_inferior(frame_bottom_prep, dets_bot)
            if frame_bottom_prep is not None
            else None
        )
        return dets_fused, dibujado_top, dibujado_bot

    def obtener_frame_renderizado_dual(self) -> Tuple[Optional[np.ndarray], Optional[np.ndarray], float]:
        """Devuelve los fotogramas anotados más recientes de ambas cámaras y su latencia de inferencia."""
        with self._lock:
            top = self._ultimo_frame_top_render.copy() if hasattr(self, "_ultimo_frame_top_render") and self._ultimo_frame_top_render is not None else None
            bot = self._ultimo_frame_bottom_render.copy() if hasattr(self, "_ultimo_frame_bottom_render") and self._ultimo_frame_bottom_render is not None else None
            lat = getattr(self, "_latencia_inferencia_ms", 0.0)
        return top, bot, lat

    def obtener_frame_renderizado(self) -> Optional[np.ndarray]:
        """Devuelve el fotograma superior renderizado más reciente."""
        top, _, _ = self.obtener_frame_renderizado_dual()
        return top
