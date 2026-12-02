# Modulos y Prototipos Legacy - Proyecto MOPPI

Este directorio reune modulos, interfaces graficas previas, scripts auxiliares, documentos historicos y pruebas aisladas que fueron reemplazados o desacoplados del sistema principal en produccion.

## Organizacion por Tipo

1. **Interfaces Graficas (`legacy/interfaces/`)**:
   - `legacy/interfaces/flet_ui/`: Prototipo inicial de interfaz desarrollado en Flet (v1.0 y v1.1). El esquema de renderizado por WebSockets/IPC introdujo latencias de 200 a 300 ms en la transmision de video en tiempo real, por lo cual se migro a CustomTkinter (`ui/dashboard_ctk.py`). Se conserva para auditoria y trazabilidad.
   - `legacy/interfaces/prototipos_ctk/`: Maquetas iniciales en CustomTkinter (`hmi.py` y `hmi_2.py`) cuyos disenos y logica de control fueron formalizados en `ui/dashboard_ctk.py`, `core/detector.py` y `hardware/serial_bridge.py`.
   - `legacy/interfaces/requirements_flet.txt`: Dependencias historicas necesarias para ejecutar de forma aislada la interfaz de Flet.

2. **Scripts Historicos (`legacy/scripts/`)**:
   - `legacy/scripts/principal.py`: Punto de entrada original del pipeline de preprocesamiento y aumento de datos (apunta al modulo `entrenamiento.scripts`).
   - `legacy/scripts/pruebas_unitarias.py`: Suite de validacion original del pipeline de preprocesamiento y aumento de datos.

3. **Documentos Historicos (`legacy/documentos/`)**:
   - `legacy/documentos/estado del arte del proyecto - V1.md`: Borrador inicial del estado del arte del proyecto (excluido del control de versiones).

4. **Pruebas Unitarias Legacy (`legacy/tests/`)**:
   - `legacy/tests/test_ui_build.py`: Prueba unitaria del arbol de widgets del prototipo Flet, aislada de `tests/` para mantener la suite de produccion independiente de Flet.

## Requisitos para Ejecucion Historica (Flet)

Si se requiere ejecutar el prototipo historico de Flet, utilice un entorno virtual aislado con las dependencias registradas en `legacy/interfaces/requirements_flet.txt`:

```bash
pip install -r legacy/interfaces/requirements_flet.txt
```
