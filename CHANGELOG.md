# Changelog

## 3.5.0 — Minutos exactos, ficha de cada clase y un asistente que cita la frase

### Lo que notarás

- **Abre en unos 3 segundos; antes tardaba más de 20.** Ahora viene como carpeta y ya no se descomprime cada vez.
- **Cada párrafo lleva su minuto real.** Gemini Transcribe 1 dice cuándo se pronunció cada palabra. Si conservas los videos, quedan además sus subtítulos.
- **Nada se pierde sin avisar.** Con los tramos de 45 minutos de la 3.4.0 faltaban siempre los últimos siete. Ahora son de 20 y, si un rato con voz volvió sin texto, se pide solo ese rato.
- **Una ficha por clase.** Resumen, temas y lo que el profesor pidió o anunció, cada cosa con su minuto.
- **Una agenda en Inicio.** Las tareas y los exámenes que se mencionaron en clase. Cada fecha se puede llevar a Google Calendar.
- **El asistente cita la frase exacta** y la muestra resaltada en su clase. Entiende «semanas 10 y 11» o «la última clase», se puede detener y acepta tus propios documentos.
- **Encuentra mejor.** El texto correcto sale primero el 83 % de las veces (antes, 57 %).
- **La cola se recupera sola** de un corte de Internet, de un Google saturado y de la cuota agotada.
- **Transcribe tus propios archivos:** arrastra un audio o un video a Manual. Solo hace falta la clave de Gemini, no una cuenta de Blackboard.
- **Entrar a Blackboard es más simple.** La contraseña se envía una sola vez, solo al formulario de tu campus, y la app avisa si fue rechazada.
- **Todo en español.** Los botones «Yes» y «No» y el menú del clic derecho seguían en inglés.

### Ventana

- Rehecha por páginas: Inicio, Clases, Manual, Material, Biblioteca, Asistente, Semanas y Estado, con la cola siempre a la vista. Ctrl+K busca en todas las clases.
- Los textos de varias líneas ya no salen cortados, y las ventanas angostas conservan lo importante.
- En una laptop con el texto ampliado, «Guardar cambios» y otros botones quedaban detrás de la barra de tareas. Ahora cada ventana se ajusta a la pantalla y el asistente deja más espacio para leer.
- Al abrir la app ya no aparece por un instante una ventanita suelta, y la barra de título sigue el tema claro u oscuro.
- Cerrar mientras trabaja pregunta si sigue en segundo plano, y cancelar una búsqueda ya no pone a transcribir lo pendiente.
- Una clase que falló se puede volver a añadir con la cola en marcha: antes repetía el mismo error sin intentarlo.
- Los archivos que le sueltas al asistente mientras prepara tus fuentes esperan su turno en vez de perderse.

### Motor

- Los errores pasajeros de Google se reintentan a los pocos segundos, y un modelo caído descansa diez minutos en lugar de frenar la clase.
- Un texto repetido en bucle se recorta sin borrar lo que viene después.
- Si Google corta su respuesta y queda un rato con voz sin texto, la clase lo avisa y conserva su video.
- Un tiempo absurdo en la respuesta ya no detiene la clase ni repite minutos.
- El enlace de una grabación que venció se renueva desde Blackboard, y una descarga en pausa sigue sin volver a entrar.
- Al pausar se cierra también el descargador de respaldo; antes podía seguir bajando por detrás.
- Corregir un TXT lo vuelve la versión buena: es la que se copia y la que lee el asistente.
- Si borras el TXT de una clase para transcribirla otra vez, la lista dice «Falta su TXT» y ya no «TXT listo».
- Un material con un nombre muy largo conserva su extensión, así que se puede abrir y consultar.
- Un curso que nunca usó Zoom ya no aparece como «No se pudo revisar».

### Privacidad y seguridad

- Librerías al día: pypdf 7.4.2 corrige una falla con archivos preparados para agotar la memoria (GHSA-vxwm-8m4v-3m2w).
- `constraints.txt` fija también las versiones de lo que traen las librerías.
- El permiso de Zoom de cada clase se guarda cifrado, sin las cookies del campus, y se borra al terminar la descarga.
- Si dos personas usan la app en la misma PC, la Biblioteca muestra a cada una solo sus clases.
- Lo que borras de tu carpeta de transcripciones o de material también sale del asistente y de la agenda.
- Los enlaces de una respuesta muestran a qué sitio llevan, y el modelo recibe los documentos como material para leer, no como órdenes.
- Restaurar un respaldo suma a lo que hay: nunca hace retroceder una clase terminada ni deshace una decisión más reciente.

### Por dentro

- El motor de transcripción, el asistente y la ventana, antes en tres archivos enormes, están separados en piezas que se entienden y se prueban por su cuenta.
- Ya no se usan embeddings ni numpy.
- La suite corre en un minuto con `tests/run_parallel.py`, en Windows y en Ubuntu.
- `scripts/preparar.ps1` deja lista una PC para trabajar y `scripts/compilar.ps1` arma y comprueba el paquete.

## 3.4.0 — Migración a Gemini Transcribe 1 (Edición Gemini)

Actualización del motor de transcripción al modelo `gemini-transcribe-1` (lanzado el 10 de diciembre de 2026):

- **Nuevo motor principal (`gemini-transcribe-1`):** reemplaza a `gemini-3.5-transcribe` en `v1beta` (`input_token_limit = 1 048 576`, `output_token_limit = 262 144`, `25` tokens de audio/s). Se conserva la etiqueta de `gemini-3.5-transcribe` en `MODEL_LABELS` para mostrar correctamente el historial previo.
- **Escalera de 3 niveles con respaldo inteligente:** `gemini-transcribe-1` (tramos de 45 min) → `gemini-3.5-transcribe` (siguiente mejor IA de transcripción, cuota propia y división automática a ≤23 min con pausa de 62 s) → `gemini-3.1-flash-lite` (cuota propia y división automática a ≤15 min).
- **Tramos de 45 min (+5 min de cola):** reduce una clase típica de 2 horas de 6 a 3 pedidos manteniendo cortes en silencio, omisión de silencios largos, caché recuperable con SHA-256, verificación de calidad y división automática si entra cualquiera de los respaldos.
- **Sin pausa forzada de 62 s:** `MIN_GAP_SECONDS` baja a `3 s` para `gemini-transcribe-1` (conservando `62 s` si se invoca `gemini-3.5-transcribe`), manteniendo la espera automática ante cualquier `retryDelay` o alta demanda `503`.
- **Protección contra eco de vocabulario en silencio inicial (`strip_vocabulary_echo`):** si `gemini-transcribe-1` recita `custom_vocabulary` al comienzo de un tramo con silencio inicial, la app lo detecta y reintenta automáticamente ese tramo sin vocabulario para recuperar todas las frases iniciales.
- **Tope de salida por modelo (`MODEL_OUTPUT_LIMITS`):** asegura que `max_output_tokens` nunca exceda el límite real del modelo activo.

## 3.3.0 — Cuota mejor aprovechada, reanudación automática y marcas de tiempo (Edición Gemini)

Versión centrada en no perder datos, cuota ni claves, cerrar fugas entre perfiles, cumplir la reanudación automática, añadir marcas de tiempo aproximadas y abrir un puente opcional hacia NotebookLM. El flujo central (Blackboard → Zoom → Gemini → TXT verificado → limpieza) y los valores medidos (tramos de 20 min, respaldo ≤15 min, 62 s entre pedidos, 25 pedidos diarios y `DAILY_LIMIT = 12`) se mantienen intactos.

### Motor de transcripción, caché y cuota

- **Tramos con poca voz clara (H4):** cuando Gemini 3.5 Transcribe devuelve un tramo «escaso» (≥15 palabras, fin `STOP`, sin otros problemas) y la medición local con ffmpeg en banda vocal (300–3000 Hz, −25 dB) detecta poca voz clara o buena densidad sobre la voz real, no se repite el pedido; queda el aviso con su intervalo, se conservan el video y las mediciones diagnósticas en el registro, y la regla puede apagarse con `SPARSE_SKIP_RETRY`.
- **Mejor intento sin degradar calidad (H5):** `pick_better_attempt` elige siempre el mejor resultado emparejado con su diagnóstico, evitando que un reintento «inventado» o en «bucle» más largo sustituya un «escaso» válido.
- **Tope de 15 min también en la transición al respaldo (H6):** si Transcribe se agota a mitad de un tramo de 20–23 min, el motor lanza `FallbackNeedsSplit` (`max_generic_seconds = 900`) y divide el tramo en mitades antes de enviarlo a Flash-Lite.
- **Subida de audio robusta (H7):** reintentos con espera progresiva ante fallos transitorios de subida (503, 429, cortes de conexión), corte inmediato ante clave inválida (401/403) y detección del estado remoto `FAILED` sin llamar a `generate_content`.
- **Cuota recordada con criterio real (H8):** los `retryDelay` menores de 600 s ya no provocan bucles nocturnos (se calcula medianoche del Pacífico + 120 s); `quota_resume_time` ignora filas vencidas o modelos ajenos a la escalera activa y la cuota recordada se limpia al cambiar la clave efectiva.
- **Turno compartido de 62 s entre clases (H9):** el espaciado entre pedidos se comparte a nivel de módulo con reloj monotónico real para evitar rechazos 429 al pasar de una clase a la siguiente.
- **Cierre común y caché protegida (H2):** la caché de tramos solo se borra después de escribir el TXT no vacío y confirmar en SQLite la ruta, huella SHA-256, estadísticas y avisos; el borrado queda confinado estrictamente a la carpeta de caché del perfil activo.
- **Avisos de calidad persistentes por tramo (H29):** el manifiesto 3.3 guarda huella SHA-256, intervalo, envío a Google y avisos por cada tramo, de modo que una pausa o reinicio nunca pierde las advertencias ni borra el video de una clase dudosa.
- **División persistente y caché de mitades (H30):** la decisión de dividir un tramo se guarda en el manifiesto antes de procesar la primera mitad y cada parte terminada queda en caché (`spans`), evitando reenviar el tramo padre o repetir partes ya hechas al reanudar.
- **Respeto a TXT editados (H3):** si el estudiante modificó el TXT registrado del propio trabajo, la app lo conserva sin gastar cuota, marca `txt_edited`, guarda la huella original y exige borrar o mover el archivo para retranscribir.
- **Conservación conservadora del video (H22, D6):** el MP4 local se conserva automáticamente cuando hay avisos de calidad, cuando el TXT fue editado, cuando la calidad de los tramos es desconocida (por ejemplo trabajos 3.2) o cuando la huella del MP4 no coincide con `video_hash` (cuando existe).
- **Clase sin voz diferenciada (H24):** si ningún tramo tuvo voz ni se envió audio a Google, la app informa que no se detectó voz (sin gasto de cuota) en lugar de decir que Gemini no devolvió texto, y nunca escribe un TXT vacío.

### Marcas de tiempo y Asistente de estudio

- **Marcas `[~H:MM]` en el TXT (H23):** insertadas aproximadamente cada 5 minutos por frase según la voz acumulada (activas por defecto y desactivables en Ajustes); los tramos en caché se guardan sin marcas y las métricas de palabras las ignoran. El asistente y la biblioteca leen estas anclas para calcular minutos reales en sus citas.
- **Timeout del cliente del asistente (H21):** `GeminiGateway.client()` aplica un timeout de 300 s por defecto y 30 s en `refresh_models` y `test_connection`.

### Cola, reanudación automática y cierre sin red

- **Cola más limpia ante pausas y errores (H10):** pausar o cancelar ya no cuenta como fallo; una clave inválida o Gemini caído detienen la tanda para no descargar videos innecesariamente.
- **Admisión de cola sin carreras (H32):** cerrar la admisión y recoger los trabajos pendientes ocurre bajo el mismo bloqueo; `enqueue` informa cuántas clases aceptó y la ventana solo amplía la tabla si fueron admitidas.
- **Reanudación automática real (H11):** al agotarse la cuota, la ventana guarda en memoria la tanda pendiente del perfil activo, la revisa cada 30 s frente al reloj real (resiste suspensión) y la retoma una sola vez al renovarse la cuota si la app sigue abierta y sin bloqueos; se desactiva en Ajustes e incluye el botón **«Cancelar espera»**.
- **Cierre local sin red ni credenciales (H31):** una clase con todos sus tramos guardados (o TXT ya presente) se completa sin pedir clave, cuota, cupo diario, enlace ni archivo privado, tanto desde **«Continuar pendientes»** como desde **Historial** (y permite abrir la ventana incluso sin clave si hay trabajo local recuperable).

### Clave de Gemini, privacidad y aislamiento entre perfiles

- **Almacén explícito de la clave (H1, H34):** `Settings.save()` ya no borra ni copia la clave de Gemini; la variable de entorno `GEMINI_API_KEY` se usa en memoria sin precargarse en los campos ni guardarse a disco.
- **Sin secretos en texto plano y migración segura (H14):** si el cifrado de Windows (DPAPI) falla, la app informa el error sin escribir texto plano y conserva la clave previa o heredada hasta verificar la migración cifrada; la importación clásica nunca copia claves en claro ni pisa una clave vigente.
- **Redacción ampliada de registros y auditoría (H15):** `redact()` oculta cabeceras `Cookie`/`Set-Cookie`, cookies conocidas (`BbRouter`, `JSESSIONID`, `_zm_*`, etc.), `Authorization` (incluido el esquema `Bearer`/`Basic`/`Token`), tokens de ruta `/rec/play|share|download/` y parámetros firmados de URL; `scripts/privacy_audit.py` bloquea además `gemini_key.json`, `importado_de_zoom2txt.json` y `actividad.log`.
- **Cookies de descarga fuera de carpetas compartidas y validación 206 (H16, H19):** las cookies de `_zoom_session` se cargan en memoria sin archivos temporales; yt-dlp usa `DATA_DIR/tmp` en lugar de la carpeta de videos; `housekeeping.sweep_stale_secrets` barre restos antiguos al iniciar; y la reanudación HTTP 206 valida `Content-Range` antes de anexar.
- **Validación de paginación y dominio en Blackboard (H20):** `nextPage` exige el mismo origen HTTPS (esquema, host y puerto) sin redirecciones a otros orígenes ni credenciales incrustadas, y las cookies restauradas se restringen al alcance del campus.
- **ZIP de respaldo con lista blanca (H17, H35):** exportar y restaurar filtran estrictamente tipos y campos portátiles, excluyendo conversaciones, fragmentos de fuentes, mazos de estudio con citas, contadores locales de uso/cuota y cualquier campo sensible.
- **Control de dueño por perfil en base de datos y visor (H18, H36):** todas las operaciones por identificador en `storage.py`, el vocabulario del curso, `RAGEngine.source_text`, la ingesta y el lector verifican el perfil activo antes de leer, modificar o borrar.

### Interfaz, estabilidad y textos

- **Reconstrucción y cierre seguros con hilos activos (H12, H33):** aceptar Ajustes espera de forma asíncrona a que terminen el asistente, el cargador de biblioteca y Estado antes de reconstruir la interfaz; cerrar la app espera también al cargador de biblioteca; y los diálogos con «Probar conexión» difieren `done()` hasta `finished` sin destruir hilos vivos.
- **Estado con cuota de Gemini (H25):** `full_health` muestra el estado local de la cuota diaria de Gemini (disponible o agotada con hora estimada de renovación en Lima) y normaliza las rutas de usuario sin distinguir mayúsculas.
- **Textos coherentes, honestidad de privacidad y menos código muerto (H26, H27, H28):** avisos y etiquetas alineados con `DAILY_LIMIT = 12` y la edición Gemini (incluida la demo); eliminados el temporizador de limpieza de YouTube, el combo oculto de visibilidad y los botones de YouTube en Historial; los textos aclaran que el borrado remoto se solicita a Google (con eliminación a las 48 h si falla) y que en la capa gratuita Google puede usar los envíos según sus términos vigentes.

### Puente a NotebookLM y preparación futura

- **Compendio opcional por curso para NotebookLM (T22):** desactivado por defecto y 100 % sin red; genera un archivo consolidado por curso (o partes de hasta 450 000 palabras) en `<carpeta de copia>/NotebookLM` para que Google Drive para Escritorio lo suba automáticamente. Incluye el documento de diseño [docs/PROPUESTA_NOTEBOOKLM.md](docs/PROPUESTA_NOTEBOOKLM.md).
- **Subida automática experimental a NotebookLM con `notebooklm-py` (T23):** desactivada por defecto; opción experimental que invoca la CLI externa de `notebooklm-py` (herramienta comunitaria **no oficial**, instalada en un entorno aparte sin añadir dependencias ni importar la librería) para crear un cuaderno por curso y subir cada clase con título legible, reintentando pendientes sin afectar nunca el flujo principal.
- **Preparación de sincronización móvil (T19, T20):** contrato puro sin red en `zoom2txt/sync_contract.py` (`class_uid`, `portable_class_record`), registro de tramos `piece_spans` y propuesta del consejo en [docs/PROPUESTA_MOVIL_Y_SINCRONIZACION.md](docs/PROPUESTA_MOVIL_Y_SINCRONIZACION.md).

### Pruebas y verificación (H13)

- **Guardia de red ampliada y ayudante `run_expected.py`:** la suite limpia `GEMINI_API_KEY`/`GOOGLE_API_KEY`, bloquea sockets, DNS (en cualquier familia) y `httpx` registrando intentos en `NETWORK_ATTEMPTS` y verificándolos en `tearDown` y al cierre de la suite.
- **Ejecución integrada:** **497 pruebas** ejecutadas con `python -m unittest discover -s tests -q` (**26 omitidas**: 25 del flujo de YouTube no incluido en la Edición Gemini y 1 en `test_v33_guard` porque `httpx` no está instalado en el entorno), incluyendo **191 pruebas** en los 25 módulos de `python tests/run_expected.py --all` (**1 omitida** por ausencia de `httpx`) y **14 pruebas** adicionales de T23 en `tests/test_v33_notebooklm_upload.py`. Auditoría completa en [docs/historial/AUDITORIA_3.3.0.md](docs/historial/AUDITORIA_3.3.0.md).

## 3.2.0 — Tramos de 20 min y vocabulario del curso (Edición Gemini)

Basado en la prueba real del 18-nov-2026 (clase de 112 min contra YouTube):

- Tramos de 20 min para Gemini 3.5 Transcribe: 6 de 6 salieron bien, sin vacíos,
  bucles ni divisiones, y la diferencia con YouTube quedó igual (7,6 %). Una
  clase de 2 h usa 6 pedidos en vez de 8: unas 4 clases al día en vez de 3.
- El respaldo general (Flash-Lite) nunca recibe más de 15 min: los tramos
  largos se parten antes de enviarse.
- Vocabulario del curso: siglas y términos en inglés extraídos del material
  indexado de Blackboard (no de transcripciones). En la prueba, «lasso» pasó
  de 0 a 14 aciertos (antes «lazo») sin empeorar la diferencia general.
- Nivel de razonamiento por modelo: Flash-Lite usa MINIMAL; los Flash nuevos
  rechazan ese valor y usan LOW.

## 3.1.0 — Edición Gemini

Edición alternativa: mismo flujo de Blackboard y Zoom, transcripción con
Gemini 3.5 Transcribe en lugar de YouTube.

- Motor nuevo (`zoom2txt/transcription/gemini_engine.py`): análisis de silencios
  con ffmpeg, tramos de ~15 min cortados en silencios, transcripción literal en
  `es-419`, verificación de cada tramo (vacío, bucle, escaso) con reintento y
  división en mitades, caché por tramo y unión en el TXT de siempre.
- Escalera de modelos: `gemini-3.5-transcribe` y, al agotar su cuota diaria (25
  pedidos), `gemini-3.1-flash-lite` con su propia cuota. La cuota agotada se
  recuerda entre clases y la cola se detiene sin descargar de más.
- Pedidos a Transcribe espaciados un minuto (límite gratuito de 10 000 tokens
  por minuto) para que los rechazos no consuman la cuota diaria.
- Primer arranque: importa ajustes, sesión de Blackboard, clave de Gemini,
  historial y biblioteca de la edición clásica; datos y videos propios desde ahí.
- Asistente inicial, Ajustes, Estado y textos sin YouTube; Estado comprueba
  ffmpeg y la clave de Gemini.
- Pruebas: 32 nuevas del motor, la escalera, la cuota, el flujo y la
  importación; las 25 del flujo de YouTube quedan omitidas con su motivo.

## 3.0.1 — Reproductor nuevo de Zoom

- Zoom cambió su página de grabaciones (`/rec/play/…`) a un reproductor nuevo
  que yt-dlp no reconoce («Unable to extract data»). La app ahora pide el
  enlace del video a la API de ese reproductor y lo descarga directamente, con
  avance real, reanudación tras pausas o cortes y renovación del enlace firmado
  si caduca. yt-dlp sigue como respaldo para el reproductor clásico y los
  enlaces con contraseña.
- Si la descarga falla, el mensaje incluye el motivo real en vez de suponer
  que la contraseña es incorrecta.

## 3.0.0 — Evolución

El flujo no cambia: Blackboard → Zoom → YouTube → subtítulos → TXT verificado → limpieza. Todo lo que lo rodea se rehízo.

### Interfaz

- Sistema de diseño nuevo («grafito y esmeralda») en modo claro y oscuro, con contraste AA verificado, iconografía Lucide en toda la app y componentes propios.
- Barra lateral por áreas (Flujo · Estudio · Control) con contador de pendientes y cupo diario siempre visible.
- **Inicio**: qué falta, qué sigue, avance S1–S16 del ciclo, cupo del día y próximas clases por transcribir.
- **Progreso real por paso**: porcentaje, velocidad y tiempo restante de la descarga de Zoom y de la subida a YouTube, y cuenta atrás hasta la siguiente consulta de subtítulos.
- **Paleta de comandos (Ctrl+K)**: ir a cualquier sección, lanzar acciones y buscar texto dentro de todas las clases y materiales. Atajos Ctrl+1…8, F5 y Ctrl+,.
- Avisos no bloqueantes al terminar cada clase o tanda; estados de cada fila como pastillas de color.
- **Biblioteca** con búsqueda por nombre, curso o contenido, orden por columnas y **lector integrado** con búsqueda resaltada.
- Sin desbordes horizontales en el tamaño mínimo de ventana (880 × 560).

### Asistente de estudio

- **Modelos al día y enrutado automático**: la app descubre qué modelos admite tu clave, usa uno ligero para conversar y uno más capaz para guías y simulacros, y salta los que agotaron su cuota hasta que se renueve. Las preferencias con modelos retirados vuelven a Automático.
- **Contexto completo cuando cabe**: con pocas fuentes marcadas el modelo lee el texto íntegro en vez de fragmentos; si excede el límite gratuito por minuto, reintenta solo con los pasajes clave.
- **Memoria de conversación** y varias conversaciones por curso.
- **Citas numeradas y verificables**: cada `[n]` abre el pasaje original (clase, página, diapositiva o minuto aproximado) y la fuente en el lector.
- **Respuesta en streaming** con botón Detener.
- **Tarjetas de repaso** y **simulacros** de opción múltiple con nota, explicación y exportación (CSV para Anki, Markdown); quedan guardados para repetirlos sin gastar cuota.
- Resumen, guía de estudio, conceptos clave y fechas/entregas en un clic.
- Modo «Solo mis fuentes» (estricto) o «Fuentes + conocimiento general» señalado aparte.
- Recuperación híbrida BM25 + embeddings con fusión de puntuaciones normalizadas y tipos de tarea de consulta/documento.

### Motor y fiabilidad

- Esquema SQLite v3 con migración atómica y copia de seguridad automática previa.
- Registro de actividad en disco con datos sensibles ocultos y rotación.
- Inventario, pendientes y portada calculados en una sola lectura; huellas SHA-256 memorizadas por identidad de archivo. La suite pasó de ~97 s a ~47 s con 44 pruebas más.
- Corregido: la sincronización de carpetas reasignaba el curso de una fuente por su nombre de archivo.
- Corregido: carrera al abrir por primera vez la base desde varios hilos.
- Corregido: el filtro Parcial/Final del asistente no reconocía la semana en nombres con fecha (`…_Semana05_2026-09-22_…`).
- Las clases se muestran con nombres legibles («Semana 5 · 22/09/2026») en fuentes y citas; el nombre real sigue en el tooltip y en disco.
- Dependencias auditadas: Pillow 13.0.0 por avisos de seguridad; cierre de ejecución regenerado.
- Opción para buscar clases nuevas al abrir la aplicación.
- 238 pruebas automatizadas con HTTP real bloqueado.

## 2.8.0 — Búsqueda de grabaciones por curso y Asistente IA en la Nube

- **Asistente IA de Estudio en la Nube (Estilo NotebookLM):** pestaña integrada con motor RAG sobre SQLite FTS5 (BM25) + Gemini Free Tier (`gemini-2.5-flash`, `gemini-2.5-flash-lite`, `gemini-embedding-001`) bajo esquema BYOK (Costo $0, sin tarjeta y 0% de ejecución de IA local en la PC).
- Ingesta automática de transcripciones verificadas y carga de materiales de curso (`.pdf`, `.pptx`, `.docx`, `.txt`, `.md`), con selector de ámbito por curso o global, filtro por semanas (Parcial/Final), botones de estudio rápido en 1 clic y exportación a Markdown.
- Selector de un curso o todos los cursos en la pantalla Clases.
- Actualización de cursos desde Blackboard sin abrir Zoom ni preparar grabaciones.
- El curso elegido se filtra antes de consultar Zoom y aplicar los límites de la tanda.
- El filtro por curso se puede combinar con una o varias semanas; sin semanas se revisa el ciclo configurado.
- Al cambiar de curso se retiran los resultados anteriores y se muestran solo sus trabajos guardados.
- Los cursos se conservan para la próxima apertura. Si un curso deja de estar disponible, la búsqueda avisa y no pasa a todos los cursos.
- Demostración sin conexión compatible con la selección de cursos y semanas.
- Pruebas de regresión para aislamiento por ID, semanas, tandas, sesiones caducadas y recuperación local.
- Cierre de la comprobación del ejecutable sin ejecutar callbacks pendientes sobre controles que se están eliminando.

## 2.7.1 — Recuperación del acceso guardado

- La ventana de acceso explica cuándo todavía falta la credencial de Blackboard.
- Permite reutilizar explícitamente la contraseña guardada por la versión anterior sin volver a escribirla.
- Permite guardar el acceso del campus desde la propia ventana de conexión.
- El acceso automático utiliza el botón nativo de inicio de sesión para conservar sus campos y controladores.

## 2.7.0 — Configuración guiada y procesamiento en lote

- Asistente de Google Cloud en seis pasos con enlaces al proyecto seleccionado.
- Instrucciones explícitas para usuarios de prueba y recuperación del error 403.
- Preparación de toda la tanda antes de consultar subtítulos por turnos; una clase lenta no bloquea las demás.
- Eliminación remota obligatoria tras verificar el TXT, independiente de la copia opcional, con reintentos persistentes.
- Acceso a Blackboard separado de la clave de grabaciones de Zoom, sesión cifrada reutilizable y acceso automático al formulario nativo cuando se guarda la contraseña del campus.
- Los fallos de red no se confunden con una sesión caducada; SSO y verificaciones institucionales mantienen su intervención necesaria.
- Estados de progreso simplificados y destino de procesamiento explicado en la configuración.
- Pruebas de regresión sin conexiones reales para cola, limpieza, configuración y acceso.

## 2.6.0 — Portfolio edition

- Recuperación automática integrada en la pantalla Clases.
- Reutilización de MP4 local y reconciliación de subidas inciertas.
- Estado persistente por clase y continuación en lote.
- Modo demo completamente sintético y sin red.
- URL de Blackboard configurada por cada usuario, sin institución predeterminada.
- Auditoría de privacidad, CI, Gitleaks y documentación de arquitectura.
