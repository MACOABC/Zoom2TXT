"""Zoom2TXT Gemini — descarga clases de Zoom desde Blackboard y las
transcribe con Gemini Transcribe 1 en un .txt listo para NotebookLM.

Edición alternativa de Zoom2TXT: mismo flujo de Blackboard y Zoom, pero sin
YouTube. Usa su propia carpeta de datos, así que puede convivir con la
edición clásica."""

__version__ = "3.4.0"
APP_NAME = "Zoom2TXT-Gemini"
DISPLAY_NAME = "Zoom2TXT Gemini"
EDITION = "gemini"
# Edición clásica de la que se importan ajustes y sesiones la primera vez.
CLASSIC_APP_NAME = "Zoom2TXT"
