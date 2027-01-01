# Cómo trabajar en Zoom2TXT

Para quien retome el proyecto, persona o IA. Lee también [docs/ESTADO.md](docs/ESTADO.md): qué está hecho, qué falta probar y por qué se decidió cada cosa.

## Qué es

Una app de escritorio para Windows (Python 3.12 y PySide6) que encuentra las clases grabadas de un estudiante en Blackboard, las transcribe con Gemini y le ayuda a estudiarlas citando la frase exacta.

Esta rama es `edicion-gemini`. La edición clásica, que usa YouTube, vive en `main` y es otro producto: no las mezcles.

## Empezar

```powershell
powershell -ExecutionPolicy Bypass -File scripts\preparar.ps1     # entorno, librerías y pruebas
.\.venv\Scripts\python.exe main.py --demo                         # la app con cursos inventados
.\.venv\Scripts\python.exe tests\run_parallel.py                  # toda la suite, en un minuto
.\.venv\Scripts\python.exe tests\run_parallel.py test_search      # solo esos módulos
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe scripts\privacy_audit.py
powershell -ExecutionPolicy Bypass -File scripts\compilar.ps1     # paquete para Windows
```

Una sola prueba:

```powershell
$env:PYTHONPATH = '.;tests'; $env:QT_QPA_PLATFORM = 'offscreen'
.\.venv\Scripts\python.exe -m unittest test_views.LibraryTests
```

## Reglas

1. **Los datos reales no se tocan.** Están en `%LOCALAPPDATA%\Zoom2TXT-Gemini`. Para probar, pon `ZOOM2TXT_DATA_DIR` en una carpeta temporal o usa la demostración.
2. **El repositorio es público.** Ni nombres, ni correos, ni la universidad, ni textos de clases, ni capturas reales. Corre `privacy_audit.py` antes de subir.
3. **Las pruebas no usan la red.** Se simula lo que respondan Blackboard, Zoom y Google. Si hace falta probar con Gemini de verdad: pocos pedidos, solo texto o audio inventado, y la clave se lee con `config.load_gemini_api_key()` sin mostrarla.
4. **Todo lo que se ve está en español claro.** También los errores. Quien usa la app puede no leer inglés ni saber qué es un modelo.
5. **El flujo esencial se conserva:** Blackboard → Zoom → transcripción → TXT verificado → limpieza. Ningún extra (ficha, NotebookLM, asistente) puede impedir que una clase termine.
6. **Los números del motor salen de mediciones.** Duración de tramos, pausas y umbrales no se cambian por intuición. Lo medido está en `docs/ESTADO.md`.
7. **Lo guardado sigue sirviendo.** Un cambio en la base sube `SCHEMA_VERSION` y trae su migración y su prueba.
8. **Lo que afirma la IA lleva a su fuente.** Si no se puede ubicar la frase, no se inventa una cita.

## Dónde está cada cosa

| Para cambiar… | Mira… |
|---|---|
| Cómo se baja, transcribe y entrega una clase | `zoom2txt/core/pipeline.py` |
| Tramos, modelos, reintentos, huecos | `zoom2txt/transcription/` |
| Qué hace la cola ante un fallo | `zoom2txt/gui/queue_worker.py`, `queue_controller.py` |
| Cursos y grabaciones de Blackboard | `zoom2txt/blackboard/client.py` |
| Cómo busca y responde el asistente | `zoom2txt/search.py`, `context.py`, `citations.py`, `assistant.py` |
| Resúmenes, tarjetas, simulacros | `zoom2txt/study.py` |
| La ficha de cada clase y la agenda | `zoom2txt/class_cards.py`, `gui/class_card.py` |
| Qué modelo se usa | `zoom2txt/ai_models.py` |
| Qué significa un error de Google | `zoom2txt/google_errors.py` |
| Colores, tamaños, componentes | `zoom2txt/gui/style.py`, `gui/widgets.py` |
| La base y los archivos | `zoom2txt/storage.py` |

El panorama completo está en [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Cómo se escribe aquí

- Comentarios, mensajes y documentos en español. Los nombres del código, en inglés.
- Un comentario explica por qué, no qué. Si un número es raro, dice de dónde sale.
- Funciones cortas y sin capas de más. Lo que ya no se usa se borra.
- Cada arreglo trae una prueba que falla sin él. El nombre de la prueba es una frase: `test_a_narrow_window_keeps_the_course_readable`.
- Las pruebas usan la app de verdad (ventana, base, hilos) y simulan solo lo que sale a Internet. Apoyos: `tests/ui_fixtures.py`, `assistant_fixtures.py`, `cache_fixtures.py` y `test_hardening.HardeningTests`.
- Datos inventados: `@example.com`, `campus.example.invalid`, «Curso de prueba».

## Trampas conocidas

**Qt y PySide6**

- Borrar un `QThread` en marcha cierra la app de golpe (código 3221226505). Un diálogo con hilos hereda de `widgets.WaitForWorkers`.
- Un `QLabel` de varias líneas con alineación en el layout recibe menos alto del que necesita y sale cortado. `test_no_text_is_cut` lo vigila.
- Cambiar la propiedad `variant` de un botón ya dibujado exige `widgets.repolish`.
- Una señal con un diccionario se declara `Signal(object)`.
- `QTimer.singleShot` va con un objeto de contexto, para que no se dispare sobre algo ya borrado.
- Las posiciones de `QTextCursor` cuentan en UTF-16: un emoji vale dos.
- Un texto que pone Qt solo sale en español si se cargó su traducción (`main.speak_spanish`).

**Windows y Python**

- OneDrive, Drive o el antivirus pueden tener abierto un archivo: escribe con `storage.atomic_write`, que espera.
- `time.monotonic()` cuenta desde que se encendió la PC: no uses 0 como «hace mucho».
- El código también corre en Linux, al menos en las pruebas de GitHub.
- Después de cambiar una librería, corre `python scripts/freeze.py` para renovar `constraints.txt`.

**Gemini**

- Google cambia modelos y cuotas varias veces al año. Antes de tocar `quota.py` o `ai_models.py`, mira la documentación oficial, no la memoria.
- El error 503 «high demand» es común y pasajero: se reintenta a los pocos segundos.
- Un modelo ligero se equivoca si tiene que calcular una fecha: dale el calendario.
- Si un campo del JSON es opcional, a veces lo omite. Lo importante va como obligatorio.

## Antes de dar algo por terminado

1. Toda la suite, `ruff` y `privacy_audit.py` en verde.
2. Si cambió algo visible, míralo: abre la demostración o renueva las imágenes con `scripts/capture_demo.py`.
3. Si cambió una librería, el arranque o un recurso, compila: `compilar.ps1` abre el ejecutable y comprueba que esté completo.
4. `CHANGELOG.md` dice qué cambia para quien usa la app. `docs/ESTADO.md`, qué quedó pendiente.
5. Una versión nueva se escribe en `zoom2txt/__init__.py`, `pyproject.toml`, `assets/version_info.txt`, `LEEME.txt` y `CHANGELOG.md`. `tests/test_release.py` avisa si falta una.
