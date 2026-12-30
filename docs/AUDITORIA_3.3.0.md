# Auditoría de la versión 3.3.0 (Zoom2TXT Gemini)

Fecha de corte: noviembre de 2026.

Este informe documenta el estado de los hallazgos **H1–H36**, las decisiones **D1–D6**, las objeciones resueltas de la revisión del plan (sección 6.2), las extensiones integradas (**T19, T20, T22 y T23**), los supuestos **S1–S7**, los riesgos **R1–R8**, los resultados reales de la suite automatizada y el cierre manual pendiente del ejecutable en Windows.

---

## 1. Tabla de hallazgos (H1–H36) y decisiones (D1–D6)

| ID | Prio | Descripción resumida | Estado | Motivo y alcance | Tarea(s) |
|---|---|---|---|---|---|
| H1 | P1 | El asistente inicial borra la clave al pulsar «Terminar» porque `Settings.save()` con la clave vacía eliminaba el archivo | Aplicado | `Settings.save()` deja de escribir o borrar secretos; la clave solo cambia con acciones explícitas del usuario | T03 |
| H2 | P1 | La caché se borra antes de confirmar el TXT en SQLite; un corte en ese instante obligaba a retranscribir | Aplicado | Cierre común: se escribe el TXT no vacío, se confirma en SQLite (`txt`, `txt_hash`, estadísticas y avisos), se verifica en disco y recién entonces se borra la caché (confinada al perfil activo) | T06, T08 |
| H3 | P1 | Un TXT editado por el estudiante se retranscribía (6–9 pedidos perdidos) | Aplicado | Se respeta el `row["txt"]` del propio trabajo (sin adoptar archivos por nombre), se marca `txt_edited`, se conserva `txt_hash_original` y no se gasta cuota; para rehacerlo, el usuario debe borrar o mover el TXT | T08 |
| H4 | P1 | Un tramo «escaso» repetía el pedido sin mejorar (caso 22-nov: 2 de 25 pedidos) | Aplicado | Puerta conservadora (`SPARSE_SKIP_RETRY`) con medición local gratuita con ffmpeg en banda vocal (300–3000 Hz, −25 dB); si se omite el reintento, se conserva el aviso con intervalo, el video y las mediciones diagnósticas | T05 |
| H5 | P1 | Un reintento «inventado» o «bucle» más largo reemplazaba un «escaso» válido y desincronizaba el diagnóstico | Aplicado | `pick_better_attempt` evalúa las parejas de diagnósticos manteniendo unidos texto y problema y preservando candidatos útiles antes de reintentos interrumpibles | T05 |
| H6 | P1 | Si Transcribe se agotaba a mitad de un tramo, Flash-Lite recibía 20–23 min (el tope medido es 15 min) | Aplicado | Atributo `max_generic_seconds` y excepción `FallbackNeedsSplit` que fuerza la división en mitades antes de llamar al respaldo sin cambiar la firma de `transcribe` | T04, T05 |
| H7 | P1 | La subida de audio carecía de reintentos y no detectaba el estado `FAILED` | Aplicado | Método `_upload` con reintentos progresivos ante errores transitorios, relanzado inmediato de `InterruptedError`, `GeminiAuthError` ante 401/403 y detección de `FAILED` en el sondeo | T04 |
| H8 | P1 | Cuota recordada: 6 h fijas sin `retryDelay`, aceptaba `retryDelay` corto (bucle nocturno), contaba filas vencidas/ajenas y no se olvidaba al cambiar de clave | Aplicado | Solo se respeta `retryDelay >= 600 s` (si no, medianoche del Pacífico + 120 s); `quota_resume_time` considera únicamente la escalera activa y filas vigentes; `clear_exhausted` al cambiar la clave en la interfaz y huella SHA-256 truncada (`key_fp`, nunca la clave) por fila en `gemini_quota` para ignorar cuotas de otra credencial efectiva | T04, T15, F104 |
| H9 | P1 | El turno de 62 s era por instancia y la clase siguiente podía recibir un 429 que contaba para los 25 pedidos | Aplicado | Turno compartido `_SHARED_LAST_CALL` a nivel de módulo cuando se usa reloj monotónico real | T04 |
| H10 | P1 | Cola: pausar contaba como fallo; con clave inválida o Gemini caído seguía descargando videos | Aplicado | `InterruptedError` y cancelación no suman fallos y detienen la tanda; `GeminiAuthError` y `GeminiUnavailable` cortan la tanda antes de descargar nuevas clases | T13 |
| H11 | P1 | La reanudación automática al renovarse la cuota se prometía pero no existía | Aplicado | Foto en memoria de la tanda pendiente del perfil activo, `QTimer` de 30 s contra reloj real, comprobación de cuota/bloqueos, botón «Cancelar espera» y ajuste `auto_resume_quota` | T13, T16 |
| H12 | P1 | Guardar Ajustes reconstruía la interfaz con hilos vivos y cerrar la app ignoraba el cargador de biblioteca | Aplicado | `_rebuild_after_settings` espera de forma no bloqueante a los hilos activos antes de reconstruir; `closeEvent` espera también al cargador de biblioteca | T17 |
| H13 | P1 | Las pruebas no bloqueaban `httpx`, los sockets ni `GEMINI_API_KEY` del entorno | Aplicado | Guardia de red en `tests/test_hardening.py` sobre DNS (cualquier familia), sockets y `httpx`, con registro de intentos (`NETWORK_ATTEMPTS`), limpieza de variables de entorno y verificación en `tearDown` y `run_expected.py` | T01 |
| H14 | P2 | Si DPAPI fallaba se escribía la clave en claro; un `gemini_key.json` en claro no se migraba; la clave heredada quedaba en `settings.json` | Aplicado | Prohibido el texto plano en todas las plataformas; migración verificada desde formato antiguo o `settings.json` conservando la copia heredada mientras falle el cifrado; importación clásica sin texto plano | T03, T09 |
| H15 | P2 | `redact` exponía el token tras `Bearer`, el token de `/rec/play/`, `BbRouter`, `JSESSIONID` y parámetros firmados | Aplicado | Reglas ampliadas en `zoom2txt/security.py` y ampliación de `BLOCKED_NAMES` en `scripts/privacy_audit.py` (`gemini_key.json`, `importado_de_zoom2txt.json`, `actividad.log`) | T02 |
| H16 | P2 | Cookies en claro en la carpeta de videos y `%TEMP%`, con restos tras cierres forzados | Aplicado | `_zoom_session` carga cookies Netscape en memoria sin disco; yt-dlp usa `DATA_DIR/tmp`; `sweep_stale_secrets` limpia restos antiguos al iniciar | T10 |
| H17 | P2 | El ZIP de respaldo copiaba la base SQLite completa | Aplicado | Exportación a una SQLite temporal con únicamente la tabla `records` filtrada por lista blanca de tipos y campos portátiles del perfil activo | T09 |
| H18 | P2 | `storage.py` borraba hijos antes de verificar dueño; `course_vocabulary` no filtraba por perfil | Aplicado | Validación de dueño dentro de la misma transacción en `storage.py` y filtro por `namespace` en `course_vocabulary` | T09, T04 |
| H19 | P2 | Una respuesta HTTP 206 se aceptaba sin comprobar `Content-Range` | Aplicado | Validación de `bytes inicio-fin/total` frente al tamaño parcial antes de anexar, con reinicio seguro desde cero si no coincide | T10 |
| H20 | P2 | `nextPage` no validaba esquema/origen y una cookie restaurada sin dominio se enviaba a cualquier servidor | Aplicado | Validación estricta de origen HTTPS (esquema, host, puerto y sin credenciales ni saltos a otro origen) y confinamiento de dominio al restaurar cookies | T11 |
| H21 | P2 | El cliente `genai` del asistente no tenía timeout | Aplicado (con deuda para 3.4) | Timeout por defecto de 300 s (`REQUEST_TIMEOUT_MS`) en `GeminiGateway.client()` y 30 s (`PROBE_TIMEOUT_MS`) en refresco de modelos y prueba de conexión; el plazo compartido parchea internos privados de `google-genai`/`httpx` y conviene simplificarlo en 3.4 | T12 |
| H22 | P2 | El video se borraba aunque quedaran tramos dudosos o el TXT estuviera editado | Aplicado | Se exige evidencia positiva de calidad; el video se conserva ante avisos, TXT editado, calidad desconocida o huella distinta del MP4 | T08 |
| H23 | P3 | El TXT no tenía marcas de tiempo y el asistente estimaba a 140 palabras por minuto | Aplicado | Marcas aproximadas `[~H:MM]` cada 5 min por frase según voz acumulada (desactivables en Ajustes); lector, biblioteca y RAG las reconocen sin contarlas como palabras | T06, T07 |
| H24 | P3 | En clases sin voz se informaba que Gemini no devolvió texto aunque no se envió audio | Aplicado | `finish_class` distingue `no_speech` y lanza un mensaje específico aclarando que no se gastó cuota; nunca escribe TXT vacíos | T06 |
| H25 | P3 | La pantalla Estado no mostraba la cuota de Gemini | Aplicado | Entrada local `gemini_quota` añadida a `full_health` y `HEALTH_ORDER`, manteniendo intactas las 9 claves de `quick_health` y `pipeline_blockers` | T18 |
| H26 | P4 | Textos incoherentes («6 clases» con límite de 12, referencias a YouTube, «eliminación remota confirmada», demo obsoleta) | Aplicado | Textos alineados con `DAILY_LIMIT = 12` y la Edición Gemini en asistente inicial, vistas, Ajustes, ventana principal y modo demo | T03, T14, T15, T17, T18 |
| H27 | P4 | Código muerto visible (temporizador de limpieza, botones de YouTube en Historial, combo oculto) | Aplicado | Eliminados `_cleanup_timer`, `_retry_cleanup`, `self.visibility` y botones de YouTube ocultos de forma permanente en Historial | T14, T15, T17 |
| H28 | P4 | Se prometía que el audio «se borra» sin matizar la dependencia de Google ni las condiciones de la capa gratuita | Aplicado | Textos precisos en asistente inicial, Ajustes y `LEEME.txt`: se solicita el borrado al terminar cada tramo (Google elimina a las 48 h si falla) y en capa gratuita aplican los términos vigentes de Google | T03, T15, T21 |
| H29 | P1 | Tras una pausa se perdían los avisos de calidad y podía borrarse el video de una clase dudosa | Aplicado | Avisos guardados por tramo en `manifest.json` y confirmados en SQLite (`gemini_warnings`, `quality_known`) antes de limpiar | T05, T06, T08 |
| H30 | P1 | Una división no se recordaba y al reanudar se volvía a pedir el tramo completo | Aplicado | `manifest["splits"]` se persiste antes de procesar la primera mitad y `manifest["spans"]` guarda cada parte terminada | T05 |
| H31 | P1 | El cierre sin red quedaba bloqueado porque la cola pedía clave y Historial exigía el archivo privado | Aplicado | `local_completion_ready`, `continuation_data` con cachés, archivo privado opcional en `RecoveryWorker` y `pipeline.py`, y arranque permitido si hay cierre local disponible | T13, T14, T16 |
| H32 | P1 | Al cerrar la tanda, una clase agregada en ese instante podía no procesarse ni reportarse | Aplicado | `_close_admission()` cierra admisión y extrae pendientes bajo el mismo bloqueo; `enqueue()` devuelve cuántas aceptó y la ventana deja las rechazadas como pendientes | T13, T16 |
| H33 | P2 | Cerrar un diálogo durante «Probar conexión» destruía un `QThread` vivo; el asistente inicial probaba en el hilo de UI | Aplicado | Prueba en segundo plano y `done()` diferido hasta `finished` sin bloquear la interfaz en asistente inicial, Ajustes y diálogo de clave | T03, T15 |
| H34 | P2 | El asistente inicial y Ajustes precargaban la clave del entorno y cambios visuales la copiaban o borraban | Aplicado | Separación estricta entre `stored_gemini_api_key()` (disco) y `GEMINI_API_KEY` (entorno solo en memoria) | T03 |
| H35 | P2 | El ZIP incluía mazos con citas literales y restaurar un ZIP antiguo pisaba contadores locales | Aplicado | Lista blanca aplicada tanto al exportar como al restaurar ZIP antiguos; mazos, fragmentos y contadores quedan excluidos | T09 |
| H36 | P2 | Lecturas y escrituras del chat, fuentes y visor por id sin comprobar el perfil | Aplicado | Verificación de perfil en `storage.py`, `rag_engine.py` (ingesta, `sync_existing_transcripts` y `sync_existing_materials`) y `reader_dialog.py` | T09, F104 |
| D1 | — | Resumen automático por clase | Descartado | NotebookLM y el botón manual del asistente ya lo cubren, y añadiría tráfico de red en la cola nocturna | — |
| D2 | — | Locks adicionales y `StateStore.update` | Diferido | Diferido a 3.4: el GIL evita corrupción estructural y el riesgo acotado se limita a contadores de uso | — |
| D3 | — | Aislamiento total por perfil en biblioteca/RAG (`file_path` único global), atribución de `namespace=''`, importación clásica reintentable y copia verificada previa a migración | Diferido | Diferido a 3.4 por implicar cambios de esquema (`SCHEMA_VERSION` sigue en 3) y mayor riesgo sobre datos guardados; en 3.3.0 se cerraron las fugas entre perfiles dentro del esquema actual | — |
| D4 | — | Borrar los módulos de YouTube | Descartado | Existen pruebas activas en la suite que los referencian y mantienen compatibilidad | — |
| D5 | — | Cambiar los valores medidos (20 min, 15 min, 62 s, 25 pedidos, `DAILY_LIMIT = 12`) | Descartado | Sin evidencia experimental nueva que justifique modificar valores ya validados | — |
| D6 | — | Huella del MP4 obligatoria antes de borrarlo | Aplicado (acotado) | Se aplica siempre que exista `video_hash` en el registro; cuando falta, se conserva la regla previa para no romper compatibilidad ni pruebas existentes | T08 |

---

## 2. Extensiones adicionales integradas en 3.3.0

Además de los hallazgos H1–H36, se integraron cuatro entregables planificados por el consejo y aprobados para esta versión:

- **T19 — Contrato de sincronización futura (`zoom2txt/sync_contract.py`):** funciones puras y sin red (`class_uid`, `portable_class_record`, `PORTABLE_FIELDS`) que definen la frontera de datos portátiles (sin rutas, URLs, cookies, tokens ni claves) para una futura sincronización móvil.
- **T20 — Propuesta móvil y de sincronización (`docs/PROPUESTA_MOVIL_Y_SINCRONIZACION.md`):** análisis comparativo y recomendación del consejo (Claude, Codex y Gemini) para una PWA privada apoyada en Firebase Spark, costos con partidas marcadas para verificación, privacidad normativa y fases.
- **T22 — Puente local a NotebookLM (`zoom2txt/notebooklm_bridge.py` y `docs/PROPUESTA_NOTEBOOKLM.md`):** compendio opcional por curso (**desactivado por defecto** y 100 % sin red) que genera un archivo consolidado por curso —o partes de hasta 450 000 palabras— en `<carpeta de copia>/NotebookLM` para su subida mediante Google Drive para Escritorio, junto con el documento de diseño comparando las alternativas oficiales y comunitarias.
- **T23 — Subida automática experimental a NotebookLM (`zoom2txt/notebooklm_upload.py`):** funcionalidad experimental **desactivada por defecto** que invoca la CLI externa del proyecto comunitario **no oficial** `notebooklm-py` mediante `subprocess.run` (sin `shell=True`, sin añadir dependencias y sin importar `notebooklm-py` ni `playwright`), creando un cuaderno por curso y subiendo cada clase con título legible. Incluye aviso visible de que **no es oficial**, que Google puede cambiarla o bloquearla, y que requiere mantener cookies de sesión de Google en una carpeta local aparte (`NOTEBOOKLM_HOME`); cualquier error queda saneado y nunca afecta la transcripción ni la copia local.

---

## 3. Objeciones resueltas (sección 6.2 del plan)

| Objeción (origen) | Resolución aplicada | Tarea(s) |
|---|---|---|
| Un video dudoso podía borrarse: avisos solo en memoria, `assemble_cached` devolvía solo texto y una clase sin palabras escribía un TXT de un salto de línea (Codex) | Avisos, intervalo, envío y huella persistidos por tramo; cierre común que verifica `video_hash`, exige al menos una palabra, confirma SQLite antes de borrar caché y conserva el video si la calidad es desconocida | T05, T06, T08 |
| El cierre local no estaba al alcance: la cola pedía credenciales y Historial exigía el archivo privado (Codex) | `continuation_data` incluye cachés; «Continuar pendientes» omite credenciales/salud si todo es local; archivo privado opcional en `RecoveryWorker` y `pipeline.py`; pruebas de extremo a extremo sin MP4, clave ni archivo privado | T13, T14, T16 |
| Tres vías de perder o copiar la clave: precarga del entorno, migración fallida seguida de `save()` e importación literal en claro (Codex) | Distinción entre `stored_gemini_api_key()` y entorno; conservación de la clave heredada hasta verificar el cifrado; importación clásica cifrada que no pisa una clave vigente | T03, T09 |
| La guardia de red abría TCP a `127.0.0.1`, el proxy no prueba el EXE y una excepción capturada dejaba pruebas en verde (Codex) | Transporte simulado sin puertos; registro obligatorio en `NETWORK_ATTEMPTS` verificado en `tearDown` y al cerrar `run_expected.py`; cierre manual del EXE en Windows desechable sin red | T01, cierre manual |
| `source_text` vivía en `rag_engine.py` y faltaban `clear_chat_session` y `delete_chat_message` (Codex, Gemini) | Validación transaccional de dueño en `storage.py`, `rag_engine.py` (incluida ingesta) y `reader_dialog.py`, cubierta con pruebas de dos perfiles | T09 |
| El ZIP seguía incluyendo citas literales en mazos y un ZIP v1 pisaba `ai_usage` (Codex) | Lista blanca estricta de tipos y campos aplicada al exportar y al restaurar ZIP antiguos; exclusión de mazos, fragmentos y contadores locales | T09 |
| Guardar una referencia al `QThread` no evitaba que su padre lo destruyera al cerrar el diálogo (Codex) | Cierre diferido de `done()` hasta la señal `finished` del hilo sin bloquear la interfaz | T03, T15 |
| Carrera al finalizar la cola al encolar nuevas clases (Codex) | Admisión cerrada y extracción de pendientes bajo el mismo bloqueo; `enqueue()` devuelve cuántas aceptó y la ventana conserva las rechazadas como pendientes; prueba con barrera | T13, T16 |
| Guardar solo las mitades permitía reenviar el tramo padre al reanudar (Codex) | La decisión de dividir se persiste en `splits` antes de procesar la primera mitad y se consulta antes de elegir modelo | T05 |
| Frase contradictoria de YouTube en pruebas, módulos sin asignar y `discover` vacío dando OK (Codex, Gemini) | Textos corregidos, asignación explícita por tarea, ayudante `tests/run_expected.py` que falla si falta un módulo o tiene 0 casos, y conteos reales de la ejecución integrada | T03, T21 y todas |
| `getaddrinfo` dejaba pasar `AF_UNSPEC` (Gemini) | Bloqueo de cualquier host no local con independencia de la familia y normalización de nombres en `bytes` | T01 |
| `assemble_cached` con manifiesto vacío o todo en silencio escribía un TXT de 1 byte (Gemini) | `pieces` vacío devuelve `None`; 0 palabras hace que `finish_class` lance el error apropiado («No se detectó voz…») y `write_transcript` rechaza texto vacío | T06, T08 |

Además, durante la implementación (incluida la corrección final F104) se resolvieron las notas obligatorias de la segunda ronda del plan: confinamiento de borrado de caché al perfil activo, arranque local sin clave cuando hay trabajo recuperable, aislamiento en visor e ingesta (incluyendo exclusión de carpetas de otros perfiles en `sync_existing_materials`), lista blanca anidada en respaldos, exigencia de evidencia positiva de calidad en trabajos 3.2, conservación de candidatos «escasos» ante cuota, verificación de migración cifrada de clave, registro completo de intentos en todas las guardias, validación de puerto y redirecciones en Blackboard, continuidad de cierres locales en tandas mixtas, asociación centralizada de la cuota a la credencial efectiva (nota #11: cada fila `gemini_quota` almacena la huella SHA-256 truncada `key_fp` de la clave efectiva —nunca la clave— y las lecturas de cuota ignoran filas de otra huella, manteniendo compatibilidad con filas heredadas sin huella), presupuesto de tiempo en pruebas de conexión, corrección de `current_meta` en `chunk_sections`, lectura tolerante de archivo privado en `pipeline.py`, verificación de tabla `records` en importación clásica, resolución dinámica de `DATA_DIR` en `work_items.py` en cada llamada vía `config.DATA_DIR` preservando compatibilidad con pruebas que parchean `work_items.DATA_DIR` (nota #18), seguridad en `closeEvent` y proyección de desplazamiento cero en `time_marks`.

---

## 4. Supuestos (S1–S7) y riesgos (R1–R8)

| ID | Tipo | Descripción | Mitigación o verificación |
|---|---|---|---|
| S1 | Supuesto | Google renueva la cuota diaria a medianoche del Pacífico (~03:00 de Lima en horario estándar; ~02:00 de marzo a noviembre) | Verificar en el registro de la próxima renovación real de cuota, sin enviar pedidos de prueba |
| S2 | Supuesto | El umbral de −25 dB en banda vocal (300–3000 Hz) separa la voz del docente del ruido del aula (heurística nueva) | Se conservan el aviso y el video; se registran mediciones a −35 dB, −50 dB y banda vocal para calibración real; `SPARSE_SKIP_RETRY` permite desactivarla; prueba condicional con ffmpeg real ejecutada |
| S3 | Supuesto | Los errores 429 (incluidos los por minuto) cuentan para el cupo diario de 25 pedidos | Asumido por prudencia; justifica el turno compartido de 62 s entre clases |
| S4 | Supuesto | Los enlaces firmados de Zoom pueden caducar antes de la reanudación de madrugada (~02:00–03:00) | Las clases sin MP4 ni caché quedan marcadas para resolver; las que ya tienen video o tramos guardados continúan normalmente |
| S5 | Supuesto | `httpx` suele instalarse junto con `google-genai`, pero puede no estar presente en todos los entornos | `test_hardening.py` lo detecta con `try/except ImportError` y la prueba de guardia `httpx` se omite limpiamente si falta (como ocurrió en esta ejecución) |
| S6 | Supuesto | Transcribe devuelve puntuación suficiente para segmentar frases al colocar marcas `[~H:MM]` | Si un tramo llegara sin puntuación, queda al menos una marca por tramo, comportamiento seguro y válido |
| S7 | Supuesto | Verificar el EXE distribuido exige un Windows desechable sin red ni dependencias globales | Si no hay Windows Sandbox (ediciones Home), usar una VM limpia o modo avión con carpetas sintéticas |
| R1 | Riesgo | La guardia de red en pruebas podría interferir con el bucle local de Windows (`socketpair` usa `127.0.0.1`) | Se permiten loopback y `AF_UNIX`; la prueba de la guardia usa transporte simulado sin abrir puertos |
| R2 | Riesgo | Si Windows DPAPI falla, la app muestra error en vez de guardar la clave en claro | Aceptado por diseño: prima la seguridad; la clave previa permanece intacta |
| R3 | Riesgo | Para retranscribir una clase cuyo TXT fue editado hay que borrar o mover el archivo | Documentado explícitamente en `LEEME.txt` y en el mensaje del registro de actividad |
| R4 | Riesgo | Pruebas de interfaz Qt en CI de Linux sin entorno gráfico | `test_hardening.py` fija `QT_QPA_PLATFORM=offscreen` antes de importar PySide6 |
| R5 | Riesgo | La guardia de Python no intercepta subprocesos externos (`ffmpeg`, `yt-dlp`) ni QtWebEngine | Los subprocesos están simulados en la suite; el paquete final se verifica en un entorno sin red (sección 7) |
| R6 | Riesgo | Cerrar un diálogo mientras corre «Probar conexión» puede demorar hasta el timeout de la sonda (30 s) | El diálogo informa «Terminando la prueba…», desactiva los botones y difiere `done()` sin congelar la interfaz |
| R7 | Riesgo | Mientras el cifrado DPAPI falle, una clave heredada en `settings.json` sigue allí | Es la única copia disponible; se elimina automáticamente en cuanto una carga posterior verifica la copia cifrada |
| R8 | Riesgo | Un manifiesto 3.2 en curso o fila antigua sin `quality_known` desconoce la calidad de sus tramos | Se exige evidencia positiva de calidad y se conserva el video local de esa clase |

### Observaciones técnicas pendientes para 3.4

- **Timeout compartido del asistente (T12, `zoom2txt/ai_gateway.py`):** para acotar con un mismo plazo de 30 s (`PROBE_TIMEOUT_MS`) el refresco del catálogo y la generación de prueba, la implementación actual parchea internos privados de `google-genai`, `httpx` y `httpcore` (p. ej. `_DeadlineNetworkBackend` / `_DeadlineNetworkStream` sobre los clientes y pools internos). Aunque pasa la suite y cumple el presupuesto de tiempo, introduce acoplamiento frágil frente a futuras versiones de `google-genai` o `httpx`; conviene simplificarlo en 3.4 apoyándose solo en las opciones públicas de timeout del SDK.

---

## 5. Verificación automatizada (cifras reales de la ejecución integrada)

Resultados obtenidos sobre el árbol integrado de la versión 3.3.0 (tras los ajustes F104), sin llamadas reales a la red (`NETWORK_ATTEMPTS` vacío):

| Comando | Resultado | Pruebas ejecutadas | Omitidas | Causa de las omisiones |
|---|---|---:|---:|---|
| `python -m unittest discover -s tests -q` | OK | 518 | 26 | **25** por flujo de YouTube no incluido en la Edición Gemini (`test_automatic_continuation`: 10, `test_hardening`: 2, `test_improvements`: 5, `test_workflow`: 2, `test_youtube_upload_recovery`: 6); **1** en `test_v33_guard.NetworkGuardTests.test_httpx_is_blocked_and_recorded` porque `httpx` no está instalado en este entorno |
| `unittest discover -s tests` (entorno virtual de empaquetado) | OK | 518 | 26 | Las mismas 26 omisiones (25 de YouTube + 1 de `httpx` no instalado en ese entorno) |
| `python tests/run_expected.py --all` | OK | 191 | 1 | **1** en `test_v33_guard.NetworkGuardTests.test_httpx_is_blocked_and_recorded` (`httpx no está instalado en este entorno`) sobre los 25 módulos `test_v33_*` registrados en `run_expected.py` |
| `python tests/run_expected.py test_v33_f104_isolation_and_quota` | OK | 4 | 0 | Ninguna (pruebas de F104; también incluidas en las 518 de `unittest discover`) |
| `python tests/run_expected.py test_v33_notebooklm_upload` | OK | 14 | 0 | Ninguna (pruebas de T23; también incluidas en las 518 de `unittest discover`) |
| `python tests/run_expected.py test_v33_version` | OK | 4 | 0 | Ninguna |
| `python scripts/privacy_audit.py` | OK (código 0) | — | — | Sin artefactos privados ni patrones prohibidos |
| `python -m ruff check .` | OK (código 0) | — | — | Sin errores de estilo ni seguridad estática |
| `python -m compileall -q main.py zoom2txt tests` | OK (código 0) | — | — | Todos los módulos compilan sin errores |

Nota: las pruebas condicionales que requieren `ffmpeg` real (`RealFfmpegTests` y la prueba de banda vocal de `test_v33_sparse`) **sí se ejecutaron y pasaron** porque `ffmpeg` estuvo disponible en el entorno de verificación.

---

## 6. Nota metodológica sobre la clase del 22-nov (H4)

El ahorro estimado de pedidos en la clase del 22-nov-2026 mediante la regla de tramos «escasos» (**H4**, `SPARSE_SKIP_RETRY`) **se simuló exclusivamente con datos sintéticos** en pruebas automatizadas y **no se midió sobre la grabación original**. La heurística de detección en banda vocal (300–3000 Hz, umbral −25 dB) conserva siempre el aviso con intervalo y el archivo MP4, y registra en el log las tres mediciones (−35 dB, −50 dB y banda vocal) para permitir su calibración con clases reales antes de considerarla definitiva (supuesto **S2**).

---

## 7. Cierre manual pendiente del paquete EXE (Windows desechable sin red)

> **Estado de publicación: PENDIENTE** hasta completar y registrar la verificación del paquete final distribuido.

La guardia de red de Python cubre los módulos de la suite, pero no a los subprocesos externos (`ffmpeg.exe`, `yt-dlp.exe`) ni a `QtWebEngine`, y `zoom2txt.spec` no empaqueta `ffmpeg.exe` dentro del ejecutable (debe ir junto al `.exe` en el ZIP de entrega). Por ello, antes de publicar la 3.3.0, el responsable de publicación debe ejecutar el cierre manual en un **Windows desechable con la red desactivada** (VM limpia o, en ediciones Home sin Windows Sandbox, modo avión):

1. **Entorno aislado:** sin red activa, sin perfiles reales montados, sin variables `GEMINI_API_KEY` ni `GOOGLE_API_KEY`, sin FFmpeg global en el `PATH`, y con `ZOOM2TXT_DATA_DIR` y `TEMP` apuntando a carpetas temporales sintéticas.
2. **Compilación del paquete:**
   ```bat
   python -m PyInstaller --noconfirm --clean zoom2txt.spec
   ```
   y preparación del paquete final junto al `ffmpeg.exe` distribuido.
3. **Autodiagnóstico sin red:**
   ```bat
   dist\Zoom2TXT-Gemini.exe --self-test <ruta_temporal_sintetica>
   ```
4. **Criterio de aprobación:** confirmar en el JSON de salida `"passed": true` y `"version": "3.3.0"`, usando el `ffmpeg.exe` del paquete distribuido y sin errores ni intentos de red.
5. **Registro de evidencia (completar al cerrar):**
   - Paquete entregable: *(pendiente)*
   - Responsable: *(pendiente)*
   - Fecha: *(pendiente)*
   - Resultado del `--self-test`: *(pendiente)*
