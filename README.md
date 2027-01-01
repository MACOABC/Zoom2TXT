# Zoom2TXT · Edición Gemini

![Portada de Zoom2TXT](docs/images/zoom2txt-cover.png)

**De las grabaciones de tus clases a texto que puedes leer, buscar y preguntar.**

[![CI](https://github.com/MACOABC/Zoom2TXT/actions/workflows/ci.yml/badge.svg?branch=edicion-gemini)](https://github.com/MACOABC/Zoom2TXT/actions/workflows/ci.yml)
[![Secret scanning](https://github.com/MACOABC/Zoom2TXT/actions/workflows/secrets.yml/badge.svg?branch=edicion-gemini)](https://github.com/MACOABC/Zoom2TXT/actions/workflows/secrets.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-1f6f5c)
![PySide6](https://img.shields.io/badge/UI-PySide6-1f6f5c)
![License MIT](https://img.shields.io/badge/license-MIT-202522)

Zoom2TXT entra a tu Blackboard, encuentra las grabaciones de Zoom de tus cursos, las baja, las transcribe con Gemini y guarda un TXT por clase con el minuto de cada párrafo. Después prepara una ficha con los temas y las fechas que mencionó el profesor, y un asistente responde tus preguntas citando la frase exacta de la clase.

> Esta rama, `edicion-gemini`, transcribe el audio con Gemini. La edición clásica, que se apoya en los subtítulos de YouTube, está en `main`.

![Recorrido por la app con datos inventados](docs/images/demo-flow.gif)

## Qué hace

- **Encuentra tus clases.** Revisa tus cursos en Blackboard y muestra lo que falta transcribir, por curso y por semana del ciclo.
- **Transcribe sola.** Baja cada grabación, corta el audio en los silencios y lo envía por tramos a Gemini Transcribe 1. Si se corta Internet, se cierra la app o se agota la cuota del día, sigue donde se quedó.
- **Cuida el texto.** Cada párrafo lleva su minuto real. Si un rato con voz volvió sin texto, pide solo ese rato. Avisa cuando un tramo es dudoso y conserva el video para revisarlo.
- **Prepara una ficha por clase.** Resumen, temas y lo que el profesor pidió o anunció. Las tareas y los exámenes pasan a una agenda y se pueden llevar a Google Calendar.
- **Responde con citas.** El asistente lee tus clases, PDF, diapositivas y documentos. Cada cita muestra la frase de donde salió y abre la fuente en ese punto.
- **Te ayuda a practicar.** Resúmenes, guías, tarjetas de repaso y simulacros con nota, hechos con tus propias fuentes.
- **Transcribe también tus archivos.** Un audio o video de tu PC, o el enlace de una grabación de Zoom.

La clave de Gemini es la tuya: la gratuita de Google AI Studio basta.

| La cola, paso a paso | La ficha de una clase |
|---|---|
| ![Cola de transcripción](docs/images/demo-queue.png) | ![Lector con la ficha de la clase](docs/images/demo-reader.png) |
| **Inicio** | **El asistente** |
| ![Inicio con la agenda](docs/images/demo-home.png) | ![Respuesta con citas](docs/images/demo-assistant.png) |

## Probarla sin cuentas

La demostración es la app de verdad con tres cursos inventados. No se conecta a nada y borra lo suyo al cerrar.

```powershell
python main.py --demo
```

## Preparar el entorno

En Windows, con [Python 3.12](https://www.python.org/downloads/) instalado:

```powershell
git clone --branch edicion-gemini https://github.com/MACOABC/Zoom2TXT.git
cd Zoom2TXT
powershell -ExecutionPolicy Bypass -File scripts\preparar.ps1
.\.venv\Scripts\python.exe main.py
```

`preparar.ps1` crea `.venv`, instala las versiones fijadas, revisa que estén `ffmpeg` y `yt-dlp` y corre las pruebas. En Linux: `python3.12 -m venv .venv`, `.venv/bin/pip install -r requirements-dev.txt` y `ffmpeg` del sistema. El ejecutable solo se compila y se prueba en Windows.

La primera vez, la app pide tres cosas: la dirección y el usuario de tu Blackboard, tu clave de Gemini y las carpetas donde guardar. Para transcribir tus propios archivos basta la clave.

## Cómo funciona

```mermaid
flowchart LR
    A[Blackboard] --> B[Grabaciones de Zoom]
    B --> C[Video en tu PC]
    C --> D[Audio en tramos<br>cortados en silencios]
    D --> E[Gemini Transcribe 1]
    E --> F[Revisión<br>y huecos reparados]
    F --> G[TXT con minutos]
    G --> H[Ficha y agenda]
    G --> I[Biblioteca y asistente]
```

Cada paso guarda lo que hizo antes de empezar el siguiente. El detalle está en [la arquitectura](docs/ARCHITECTURE.md).

## Probar y revisar los cambios

```powershell
.\.venv\Scripts\python.exe tests\run_parallel.py      # toda la suite, en un minuto
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe scripts\privacy_audit.py   # nada privado en el repositorio
```

Las pruebas bloquean la red: ninguna toca Blackboard, Zoom ni Gemini. GitHub repite todo en Windows y Ubuntu, revisa las librerías con `pip-audit` y busca secretos en el historial con Gitleaks.

## Compilar para Windows

```powershell
powershell -ExecutionPolicy Bypass -File scripts\compilar.ps1
```

Deja en `release\` la carpeta lista para usar y su ZIP, con `ffmpeg` y `yt-dlp` incluidos, después de comprobar que el ejecutable abre y trae todas sus piezas.

## Atajos

| Atajo | Acción |
|---|---|
| Ctrl+K | Buscar en todas las clases o ir a cualquier parte |
| Ctrl+1 … Ctrl+8 | Ir a cada sección, en el orden de la barra lateral |
| F5 | Buscar clases nuevas, o material en esa sección |
| Ctrl+, | Ajustes |
| Enter · Mayús+Enter | Enviar la pregunta · salto de línea |
| Ctrl+F, F3 | Buscar en el lector |
| Espacio, ← →, 1, 2 | Voltear y calificar tarjetas |

## Privacidad y límites

- Tus contraseñas van al almacén seguro del sistema. La clave de Gemini y las sesiones se guardan cifradas para tu usuario; si no se pueden cifrar, no se guardan.
- El audio se envía a Gemini por tramos y la app pide borrarlo al terminar cada uno. Si ese pedido falla, Google lo elimina a las 48 horas.
- Con una clave gratuita, Google puede usar lo que le envías para mejorar sus productos. Con una de pago, no.
- La búsqueda automática depende de Blackboard Learn Ultra con Zoom integrado. Otra universidad puede necesitar ajustes.
- Gemini se equivoca a veces. Por eso cada respuesta, tema y fecha lleva a la frase de la clase.
- El repositorio no contiene clases, nombres ni capturas de cuentas reales.

## Para seguir con el proyecto

- [AGENTS.md](AGENTS.md): cómo trabajar en el código, para personas e IAs.
- [docs/ESTADO.md](docs/ESTADO.md): qué está hecho, qué falta probar y qué sigue.
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

## Licencia

[MIT](LICENSE). La tipografía Inter se distribuye con la SIL Open Font License, y los íconos Lucide, con su licencia ISC/MIT (`assets/LICENSE.lucide.txt`).
