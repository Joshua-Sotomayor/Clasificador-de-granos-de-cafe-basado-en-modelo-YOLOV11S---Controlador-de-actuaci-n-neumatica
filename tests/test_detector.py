"""
Pruebas Unitarias para YOLODetector
Valida la inicialización del detector, generación sintética de frames y despacho en cola.
"""

import os
import sys
import inspect
import threading
import unittest
import queue
import time
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.detector import YOLODetector


class TestYOLODetector(unittest.TestCase):
    def setUp(self):
        self.cola = queue.Queue(maxsize=5)
        self.detector = YOLODetector(
            ruta_modelo="modelo_inexistente_para_prueba.pt",
            fuente_video="demo",
            cola_salida=self.cola,
        )

    def tearDown(self):
        self.detector.detener()

    def test_modo_simulado_fallback(self):
        """Verifica que active modo simulado si el modelo no existe."""
        self.assertTrue(self.detector.modo_simulado)

    def test_generacion_frame_sintetico(self):
        """Verifica la generación correcta de frame y anotación de detecciones."""
        frame = self.detector._generar_frame_sintetico()
        self.assertIsNotNone(frame)
        self.assertEqual(len(frame.shape), 3)

        detecciones, frame_anotado = self.detector._procesar_frame(frame)
        self.assertIsInstance(detecciones, list)
        self.assertGreater(len(detecciones), 0)

        # Validar estructura de las detecciones
        det = detecciones[0]
        self.assertIn("clase_id", det)
        self.assertIn("nombre_clase", det)
        self.assertIn("confianza", det)
        self.assertIn("caja", det)
        self.assertIn("es_defecto", det)

    def test_flujo_multihilo_cola(self):
        """Verifica que el productor despache payloads válidos a la cola."""
        self.detector.iniciar()
        time.sleep(0.3)

        payload = self.cola.get(timeout=2.0)
        self.assertIsNotNone(payload)
        self.assertIn("frame_base64", payload)
        self.assertIn("detecciones", payload)
        self.assertIn("fps", payload)
        self.assertIn("latencia_ms", payload)
        self.assertIn("valvula_activa", payload)

        self.detector.detener()
        self.assertFalse(self.detector._ejecutando)

    def test_clahe_apagado_por_defecto(self):
        """Verifica que CLAHE este deshabilitado por defecto y no altere el frame."""
        self.assertFalse(self.detector.usar_clahe)
        self.assertAlmostEqual(self.detector.clahe_clip_limit, 2.0)
        self.assertEqual(self.detector.clahe_tile_grid, (8, 8))

        frame = np.full((64, 64, 3), 120, dtype=np.uint8)
        with patch("core.detector.aplicar_normalizacion_clahe") as mock_clahe:
            salida = self.detector._preprocesar_frame_inferencia(frame)
            mock_clahe.assert_not_called()
        self.assertIs(salida, frame)

    def test_clahe_configurable_por_entorno(self):
        """Valida activacion de CLAHE y lectura de clip_limit y tile_grid desde entorno."""
        env = {
            "MOPI_USAR_CLAHE": "1",
            "MOPI_CLAHE_CLIP_LIMIT": "3.5",
            "MOPI_CLAHE_TILE_GRID": "6,6",
        }
        with patch.dict(os.environ, env):
            det = YOLODetector(
                ruta_modelo="modelo_inexistente_para_prueba.pt",
                fuente_video="demo",
                cola_salida=queue.Queue(maxsize=2),
            )
            self.assertTrue(det.usar_clahe)
            self.assertAlmostEqual(det.clahe_clip_limit, 3.5)
            self.assertEqual(det.clahe_tile_grid, (6, 6))

            frame = np.full((64, 64, 3), 100, dtype=np.uint8)
            with patch("core.detector.aplicar_normalizacion_clahe", return_value=frame) as mock_clahe:
                det._preprocesar_frame_inferencia(frame)
                mock_clahe.assert_called_once_with(frame, clip_limit=3.5, tile_grid_size=(6, 6))

        with patch.dict(os.environ, {"MOPI_USAR_CLAHE": "si", "MOPI_CLAHE_TILE_GRID": "4x8"}):
            det_x = YOLODetector(ruta_modelo="modelo_inexistente_para_prueba.pt", fuente_video="demo")
            self.assertTrue(det_x.usar_clahe)
            self.assertEqual(det_x.clahe_tile_grid, (4, 8))

        with patch.dict(os.environ, {"MOPI_CLAHE_TILE_GRID": "4"}):
            det_single = YOLODetector(ruta_modelo="modelo_inexistente_para_prueba.pt", fuente_video="demo")
            self.assertEqual(det_single.clahe_tile_grid, (4, 4))

        with patch.dict(os.environ, {"MOPI_CLAHE_TILE_GRID": "0,-2"}):
            det_bad = YOLODetector(ruta_modelo="modelo_inexistente_para_prueba.pt", fuente_video="demo")
            self.assertEqual(det_bad.clahe_tile_grid, (8, 8))

    def test_desacoplamiento_eventos_sin_sleep_rigido(self):
        """Valida sincronizacion por threading.Event sin time.sleep fijo en los bucles."""
        self.assertIsInstance(self.detector._evento_nuevo_frame, threading.Event)
        self.assertIsInstance(self.detector._evento_detener, threading.Event)

        src_captura = inspect.getsource(YOLODetector._bucle_captura_video)
        src_inferencia = inspect.getsource(YOLODetector._bucle_inferencia_yolo)
        self.assertNotIn("time.sleep(", src_captura)
        self.assertNotIn("time.sleep(", src_inferencia)

        self.detector.iniciar()
        self.assertFalse(self.detector._evento_detener.is_set())
        self.detector.iniciar_clasificacion()

        deadline = time.time() + 2.0
        while self.detector._ciclo_inferencia < 1 and time.time() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(self.detector._ciclo_inferencia, 1)

        self.detector.pausar()
        self.assertFalse(self.detector.clasificacion_activa)
        self.detector.reanudar()
        self.assertTrue(self.detector.clasificacion_activa)
        self.detector.detener_clasificacion()
        self.assertFalse(self.detector.clasificacion_activa)

        self.detector.detener()
        self.assertTrue(self.detector._evento_detener.is_set())
        self.assertTrue(self.detector._evento_nuevo_frame.is_set())

    def test_fps_limite_inferencia_env(self):
        """Valida MOPI_FPS_LIMITE=0 (sin techo rigido) vs valor positivo."""
        self.assertEqual(self.detector.fps_limite_inferencia, 0.0)

        with patch.dict(os.environ, {"MOPI_FPS_LIMITE": "12.5"}):
            det_lim = YOLODetector(
                ruta_modelo="modelo_inexistente_para_prueba.pt",
                fuente_video="demo",
                cola_salida=queue.Queue(maxsize=2),
            )
            self.assertAlmostEqual(det_lim.fps_limite_inferencia, 12.5)

        # Verificar que un limite positivo (e.g. 5 FPS) acota ciclos de inferencia por ventana temporal
        det_acotado = YOLODetector(
            ruta_modelo="modelo_inexistente_para_prueba.pt",
            fuente_video="demo",
            cola_salida=queue.Queue(maxsize=5),
        )
        det_acotado.fps_limite_inferencia = 5.0
        det_acotado._ejecutando = True
        det_acotado.clasificacion_activa = True
        det_acotado._frame_top_reciente = np.zeros((64, 64, 3), dtype=np.uint8)
        det_acotado._frame_bottom_reciente = np.zeros((64, 64, 3), dtype=np.uint8)
        det_acotado._evento_nuevo_frame.set()

        def _disparar_eventos():
            fin = time.time() + 0.35
            while time.time() < fin and det_acotado._ejecutando:
                det_acotado._evento_nuevo_frame.set()
                time.sleep(0.005)
            det_acotado._ejecutando = False
            det_acotado._evento_detener.set()
            det_acotado._evento_nuevo_frame.set()

        t_trig = threading.Thread(target=_disparar_eventos, daemon=True)
        t_trig.start()
        det_acotado._bucle_inferencia_yolo()
        t_trig.join(timeout=1.0)
        self.assertLessEqual(det_acotado._ciclo_inferencia, 4)

        # Con limite 0.0 (sin techo rigido) el mismo intervalo ejecuta significativamente mas ciclos
        det_libre = YOLODetector(
            ruta_modelo="modelo_inexistente_para_prueba.pt",
            fuente_video="demo",
            cola_salida=queue.Queue(maxsize=5),
        )
        det_libre.fps_limite_inferencia = 0.0
        det_libre._ejecutando = True
        det_libre.clasificacion_activa = True
        det_libre._frame_top_reciente = np.zeros((64, 64, 3), dtype=np.uint8)
        det_libre._frame_bottom_reciente = np.zeros((64, 64, 3), dtype=np.uint8)
        det_libre._evento_nuevo_frame.set()

        def _disparar_eventos_libre():
            fin = time.time() + 0.35
            while time.time() < fin and det_libre._ejecutando:
                det_libre._evento_nuevo_frame.set()
                time.sleep(0.005)
            det_libre._ejecutando = False
            det_libre._evento_detener.set()
            det_libre._evento_nuevo_frame.set()

        t_trig_libre = threading.Thread(target=_disparar_eventos_libre, daemon=True)
        t_trig_libre.start()
        det_libre._bucle_inferencia_yolo()
        t_trig_libre.join(timeout=1.0)
        self.assertGreater(det_libre._ciclo_inferencia, det_acotado._ciclo_inferencia)


if __name__ == "__main__":
    unittest.main()
