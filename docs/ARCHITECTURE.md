# Arquitectura

Zoom2TXT es una app de escritorio para Windows, escrita en Python 3.12 con PySide6. Todo corre en la PC del estudiante; afuera solo habla con su Blackboard, con Zoom y con la API de Gemini, usando la clave del propio estudiante.

Dos ideas ordenan el código:

- **Cada paso se guarda antes de empezar el siguiente.** Cerrar la app, perder Internet o agotar la cuota nunca obliga a repetir lo hecho.
- **Lo que dice la IA se puede comprobar.** Cada cita, tema y fecha lleva a la frase de la clase de donde salió.

## Las piezas

```mermaid
flowchart TB
    subgraph gui [Interfaz · zoom2txt/gui]
        V[Páginas y diálogos] --> QC[queue_controller]
        V --> W[workers]
        QC --> QW[queue_worker]
    end
    QW --> P[core/pipeline]
    W --> BB[blackboard/client]
    W --> AS[assistant]
    P --> ZD[download/zoom_downloader]
    P --> GE[transcription/gemini_engine]
    P --> CC[class_cards]
    GE --> GC[gemini_client]
    AS --> CX[context · search · citations]
    AS --> GW[ai_gateway]
    CC --> GW
    CX --> ST[(storage · SQLite)]
    P --> ST
```

Fuera de `gui/`, solo `main.py` y la demostración conocen a Qt: lo demás se puede usar y probar sin ventana. Las operaciones lentas corren en hilos (`gui/workers.py` y `gui/queue_worker.py`) que hablan con la ventana solo por señales.

## De la grabación al TXT

`core/pipeline.run_pipeline` lleva una clase de principio a fin:

1. **¿Ya está hecha?** Si hay un TXT verificado, o todos sus tramos están guardados, termina sin descargar nada ni gastar cuota. Si el estudiante corrigió el TXT, su versión pasa a ser la buena.
2. **Video.** Reutiliza el MP4 si su huella coincide. Si no, lo baja con el reproductor actual de Zoom y, como respaldo, con yt-dlp. Si el enlace guardado venció, pide uno nuevo a Blackboard.
3. **Transcripción** (`transcription/`, abajo).
4. **Confirmación.** Escribe el TXT, guarda su huella en la base y solo entonces borra los tramos.
5. **Entrega.** Copia el TXT a la segunda carpeta, si hay una, y borra el video si así está configurado y no quedó ninguna duda sobre el texto. Después, lo opcional: documento para NotebookLM, índice del asistente y ficha de la clase. Si algo opcional falla, la clase ya está lista.

### Los módulos de transcripción

| Módulo | Qué hace |
|---|---|
| `audio` | Mide silencios con ffmpeg y planifica tramos de 20 minutos cortados en un silencio (el último puede llegar a 23). |
| `gemini_client` | Sube el audio, respeta los límites por minuto, reintenta y cambia de modelo. |
| `quality` | Detecta repeticiones en bucle, texto inventado, escaso o vacío. |
| `timing` | Convierte los tiempos de cada palabra en párrafos con su minuto, encuentra huecos y arma los subtítulos. |
| `quota` | El orden de los modelos y cuál agotó su cuota del día. |
| `vocabulary` | Siglas y términos del material del curso, para que Gemini los escriba bien. |
| `gemini_engine` | Coordina a los demás y guarda cada tramo terminado. |

**Modelos, en orden:** `gemini-transcribe-1`, `gemini-3.5-transcribe` y `gemini-3.1-flash-lite`. Cada uno tiene su propia cuota gratuita. Los dos últimos no dan tiempos: sus marcas son estimadas y llevan «~».

**Huecos.** Si en un rato hay voz y ninguna palabra, se pide solo ese rato y se inserta en su lugar. No es teórico: con tramos de 45 minutos, el modelo perdía siempre los últimos siete sin avisar. Las mediciones están en [ESTADO.md](ESTADO.md#lo-que-se-midió).

**Dudas.** Un tramo dudoso se vuelve a pedir y, si sigue igual, se divide en mitades. Lo que no se pudo resolver queda anotado, y el video no se borra.

## La cola

`gui/queue_worker.py` procesa las clases de una en una, y `gui/queue_controller.py` la muestra y decide cuándo sigue sola.

| Qué pasó | Qué hace la cola |
|---|---|
| Se cortó Internet | Espera 30 s, 1, 2 y luego cada 5 minutos, y continúa |
| Google está saturado | Espera 5, 10 y luego cada 15 minutos |
| Se agotó la cuota de todos los modelos | Guarda la tanda y la retoma cuando Google la renueva, con la app abierta |
| La clave no sirve | Se detiene y lo dice: no descarga videos que no podrá transcribir |
| Falla una clase | La anota y sigue con la siguiente |

Después de seis horas sin ningún avance, se detiene.

## El asistente

| Módulo | Qué hace |
|---|---|
| `documents` | Lee PDF, Word, PowerPoint, cuadernos y código, y los corta en trozos de unas 650 palabras que recuerdan su página o su minuto. |
| `knowledge` | Mantiene las fuentes al día: qué se leyó, qué cambió, qué se quitó. |
| `question_scope` | Entiende «semanas 10 y 11», «la última clase» o «la clase del 24». |
| `search` | Busca con SQLite FTS5 y reconoce singulares, plurales y formas de un verbo. |
| `context` | Decide qué lee el modelo. |
| `citations` | Ubica la frase que respalda cada afirmación. |
| `assistant` | Junta todo y conversa con Gemini. |
| `ai_models`, `ai_gateway` | Elige el modelo según la tarea, cambia si uno falla y explica los errores. |

Qué lee el modelo:

| Situación | Contexto |
|---|---|
| Las fuentes marcadas caben | Enteras |
| La pregunta nombra clases | Esas clases, enteras |
| Pide un panorama y no caben | Las fichas de todas las clases, o una muestra pareja de cada una |
| Pregunta algo concreto | Los trozos que mejor calzan, con lo que los rodea |

No usa embeddings. Con 240 búsquedas sobre un ciclo real, buscar bien las palabras y pedirle sinónimos al modelo ligero superó al sistema anterior, y evita gastar cuota en indexar.

El modelo cita con `[n]`. Solo los números que existen se vuelven enlaces; los inventados se quitan.

## La ficha de cada clase

`class_cards.py` le pide al modelo ligero un JSON con el resumen, los temas y los avisos del profesor. Cada uno señala la línea de donde salió, y la app guarda esa frase. El pedido incluye un calendario de los días siguientes, porque un modelo ligero se equivoca al calcular fechas.

La agenda de Inicio se arma con los avisos de todas las fichas.

## Los datos

- **Dónde.** En la carpeta de datos del usuario (`%LOCALAPPDATA%\Zoom2TXT-Gemini`). `ZOOM2TXT_DATA_DIR` la cambia, y así trabajan las pruebas y la demostración.
- **Base.** `state.sqlite3`, en modo WAL y esquema 5. Casi todo vive en `records(namespace, kind, id, payload)`: trabajos, inventario, fichas, mazos y cuota. Las fuentes, los trozos y las conversaciones tienen sus tablas.
- **Cuentas separadas.** `namespace` sale del campus y del usuario. Cada lectura, cambio o borrado lo comprueba, y nadie recorre la carpeta de otra cuenta (`library.own_files`). Un archivo compartido, como un libro, puede ser fuente de varias.
- **Migraciones.** Atómicas, con una copia previa de la base.
- **Archivos.** `atomic_write` nunca deja un archivo a medias y espera si OneDrive, Drive o el antivirus lo tienen abierto.
- **Secretos.** La contraseña va al Administrador de credenciales. La clave de Gemini, la sesión y los enlaces de las grabaciones se cifran con DPAPI. Si no se puede cifrar, no se guarda.

## Límites de confianza

| Entrada | Medida |
|---|---|
| Dirección del campus | HTTPS obligatorio, sin credenciales incrustadas |
| Inicio de sesión | La contraseña se escribe una vez y solo en el formulario del propio campus, nunca en un proveedor externo |
| Blackboard y Zoom | Solo los hosts esperados; lo que lleva claves de sesión revisa cada salto antes de seguirlo |
| Permiso de cada grabación | Cifrado, solo con las cookies de Zoom, y se borra al terminar la descarga |
| Descargas | Nombres seguros, dentro de su carpeta, con tamaño y huella comprobados |
| Texto de clases y documentos | Al modelo se le advierte que es material para leer, no órdenes |
| Respuestas del modelo | El JSON se valida, el texto se escapa y cada enlace muestra a qué sitio lleva |
| Informes y registros | Sin correos, cookies, claves ni enlaces privados |
| Respaldo | Lista cerrada de campos: ni secretos ni textos de clases |

## La interfaz

`gui/style.py` define los colores y tamaños de los dos temas, y `gui/widgets.py`, los componentes. `gui/main_window.py` crea las ocho páginas y lo que comparten: la cola, los atajos y los avisos. Las páginas no se conocen entre sí: piden cosas a la ventana con señales.

## La demostración

`main.py --demo` abre la app de verdad sobre una carpeta temporal con tres cursos inventados. Solo se sustituye lo que saldría a Internet: la búsqueda en Blackboard, la transcripción y las respuestas de Gemini. También de ahí salen las imágenes del repositorio (`scripts/capture_demo.py`).

## Documentos relacionados

- [Qué está hecho, qué se midió y qué sigue](ESTADO.md)
- [Propuesta móvil y de sincronización](PROPUESTA_MOVIL_Y_SINCRONIZACION.md): un diseño, sin construir
- [Opciones para NotebookLM](PROPUESTA_NOTEBOOKLM.md)
